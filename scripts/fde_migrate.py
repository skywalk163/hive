#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE 治理 JSON schema 体检（T-1557，fde.schema.check/v1，纯只读）。

扫描协调仓里的治理 JSON 并校验 schema 版本与关键字段：
  - discovery/*.sign.json    fde.sign/v1      （签字记录：series/doc/events + 哈希链）
  - discovery/*.attest.json  fde.attest/v1    （外部签署凭证：series/attests 关键字段）
  - contracts/*.json         fde.contract/v1  （合同台账：复用 hive_contract 校验）
  - tenants/*.json           fde.tenant/v1    （租户档案：复用 hive_tenant 校验）
  - artifacts/*.json         hive.artifact/v1 （大文件指针：复用 hive_fde 校验关键字段与 sha256 形状，T-1638）

用法：
    python scripts/fde_migrate.py --check [--dir .] [--json]

说明：当前只有 `--check` 只读体检口径，不实现破坏性迁移、不改任何文件；
未知 schema / 坏 JSON / invalid 字段 → 该项 ok=False，整体 exit 1。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

try:
    import hive_contract  # noqa: E402
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_contract = None  # type: ignore[assignment]
try:
    import hive_tenant  # noqa: E402
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_tenant = None  # type: ignore[assignment]

CHECK_SCHEMA = "fde.schema.check/v1"
KNOWN_SCHEMAS = {
    "sign": "fde.sign/v1",
    "attest": "fde.attest/v1",
    "contract": "fde.contract/v1",
    "tenant": "fde.tenant/v1",
    "artifact": "hive.artifact/v1",
}


def _item(path: str, schema: str, ok: bool, detail: str) -> dict:
    return {"path": path, "schema": schema, "ok": bool(ok), "detail": detail}


def _check_sign(data, stem: str) -> tuple:
    expected = KNOWN_SCHEMAS["sign"]
    schema = str(data.get("schema") or "") if isinstance(data, dict) else ""
    if not isinstance(data, dict):
        return schema, False, "不是 JSON 对象"
    if schema != expected:
        return schema, False, f"未知或缺失 schema：{schema!r}（应为 {expected}）"
    errs = []
    if str(data.get("series") or "") != stem:
        errs.append(f"series={data.get('series')!r} 与文件名 {stem!r} 不一致")
    if not str(data.get("doc") or "").strip():
        errs.append("doc 不能为空")
    events = data.get("events")
    if not isinstance(events, list) or not events:
        errs.append("events 缺失或为空")
    else:
        for idx, ev in enumerate(events, 1):
            if not isinstance(ev, dict):
                errs.append(f"events 第 {idx} 条不是对象")
                continue
            for key in ("action", "signer", "at", "hash"):
                if not str(ev.get(key) or "").strip():
                    errs.append(f"events 第 {idx} 条缺 {key}")
    vr = hive_fde.verify_sign_chain(data)
    if not vr.get("ok"):
        errs.extend(str(x) for x in (vr.get("errors") or ["签字链校验失败"]))
    if errs:
        return schema, False, "；".join(errs)
    return schema, True, f"events {len(events)} 条，签字链有效"


def _check_attest(data, stem: str) -> tuple:
    expected = KNOWN_SCHEMAS["attest"]
    schema = str(data.get("schema") or "") if isinstance(data, dict) else ""
    if not isinstance(data, dict):
        return schema, False, "不是 JSON 对象"
    if schema != expected:
        return schema, False, f"未知或缺失 schema：{schema!r}（应为 {expected}）"
    errs = []
    if str(data.get("series") or "") != stem:
        errs.append(f"series={data.get('series')!r} 与文件名 {stem!r} 不一致")
    doc = str(data.get("doc") or "").strip()
    if doc and doc != f"discovery/{stem}.md":
        errs.append(f"doc={doc!r} 应为 discovery/{stem}.md")
    attests = data.get("attests")
    if not isinstance(attests, list) or not attests:
        errs.append("attests 缺失或为空")
    else:
        for idx, a in enumerate(attests, 1):
            if not isinstance(a, dict):
                errs.append(f"attests 第 {idx} 条不是对象")
                continue
            for key in ("provider", "signer", "at", "doc_sha256", "proof",
                        "proof_sha256"):
                if not str(a.get(key) or "").strip():
                    errs.append(f"attests 第 {idx} 条缺 {key}")
    if errs:
        return schema, False, "；".join(errs)
    return schema, True, f"attests {len(attests)} 条"


def _check_contract(data, stem: str) -> tuple:
    expected = KNOWN_SCHEMAS["contract"]
    schema = str(data.get("schema") or "") if isinstance(data, dict) else ""
    if not isinstance(data, dict):
        return schema, False, "不是 JSON 对象"
    if schema != expected:
        return schema, False, f"未知或缺失 schema：{schema!r}（应为 {expected}）"
    if hive_contract is None:
        return schema, False, "hive_contract 不可用，无法校验合同字段"
    errs = hive_contract.validate_contract_data(data, stem)
    if errs:
        return schema, False, "；".join(str(e) for e in errs)
    return schema, True, f"status={data.get('status')}"


def _check_tenant(data, stem: str) -> tuple:
    expected = KNOWN_SCHEMAS["tenant"]
    schema = str(data.get("schema") or "") if isinstance(data, dict) else ""
    if not isinstance(data, dict):
        return schema, False, "不是 JSON 对象"
    if schema != expected:
        return schema, False, f"未知或缺失 schema：{schema!r}（应为 {expected}）"
    if hive_tenant is None:
        return schema, False, "hive_tenant 不可用，无法校验租户字段"
    errs = hive_tenant.validate_tenant_data(data, stem)
    if errs:
        return schema, False, "；".join(str(e) for e in errs)
    return schema, True, f"series {len(data.get('series') or [])} 个"


def _check_artifact(data, stem: str) -> tuple:
    """校验大文件指针（hive.artifact/v1）：关键字段 + sha256 形状 + 文件名=id。"""
    expected = KNOWN_SCHEMAS["artifact"]
    schema = str(data.get("schema") or "") if isinstance(data, dict) else ""
    if not isinstance(data, dict):
        return schema, False, "不是 JSON 对象"
    if schema != expected:
        return schema, False, f"未知或缺失 schema：{schema!r}（应为 {expected}）"
    errs = list(hive_fde.artifact_pointer_errors(data))
    if str(data.get("id") or "") != stem:
        errs.append(f"id={data.get('id')!r} 与文件名 {stem!r} 不一致")
    if errs:
        return schema, False, "；".join(str(e) for e in errs)
    return schema, True, (f"task={data.get('task')} kind={data.get('kind')} "
                          f"state={data.get('state')}")


_CHECKERS = {
    "sign": _check_sign,
    "attest": _check_attest,
    "contract": _check_contract,
    "tenant": _check_tenant,
    "artifact": _check_artifact,
}


def _collect(root: Path) -> list:
    """收集 (相对路径, 类型, 文件路径)，按相对路径排序。"""
    found = []
    ddir = root / "discovery"
    if ddir.is_dir():
        for p in ddir.glob("*.sign.json"):
            if p.is_file():
                found.append((p.relative_to(root).as_posix(), "sign", p))
        for p in ddir.glob("*.attest.json"):
            if p.is_file():
                found.append((p.relative_to(root).as_posix(), "attest", p))
    cdir = root / "contracts"
    if cdir.is_dir():
        for p in cdir.glob("*.json"):
            if p.is_file():
                found.append((p.relative_to(root).as_posix(), "contract", p))
    tdir = root / "tenants"
    if tdir.is_dir():
        for p in tdir.glob("*.json"):
            if p.is_file():
                found.append((p.relative_to(root).as_posix(), "tenant", p))
    adir = root / "artifacts"
    if adir.is_dir():
        for p in adir.glob("*.json"):
            if p.is_file():
                found.append((p.relative_to(root).as_posix(), "artifact", p))
    found.sort(key=lambda x: x[0])
    return found


def check_schema(root) -> dict:
    """只读扫描治理 JSON 并校验 schema 版本/关键字段（fde.schema.check/v1）。"""
    root_p = Path(root).expanduser().resolve()
    items = []
    for rel, kind, path in _collect(root_p):
        stem = path.name[:-len(".sign.json")] if kind == "sign" else (
            path.name[:-len(".attest.json")] if kind == "attest" else path.stem)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            items.append(_item(rel, "", False, f"不是合法 JSON：{exc}"))
            continue
        try:
            schema, ok, detail = _CHECKERS[kind](data, stem)
        except Exception as exc:  # noqa: BLE001 - 单项异常如实标失败
            items.append(_item(rel, "", False, f"校验异常：{exc}"))
            continue
        items.append(_item(rel, schema, ok, detail))
    return {
        "schema": CHECK_SCHEMA,
        "ok": all(it["ok"] for it in items),
        "checked": len(items),
        "items": items,
    }


def format_text(result: dict) -> str:
    failed = [it for it in result["items"] if not it["ok"]]
    lines = [
        f"FDE 治理 schema 体检（{result.get('schema') or CHECK_SCHEMA}）："
        f"检查 {result.get('checked', 0)} 个文件，未通过 {len(failed)} 个",
    ]
    for it in result["items"]:
        tag = "OK  " if it["ok"] else "FAIL"
        schema = it.get("schema") or "（未知/坏 JSON）"
        lines.append(f"[{tag}] {it['path']}  {schema}：{it['detail']}")
    lines.append(f"结论：{'通过' if result.get('ok') else '未通过'}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="FDE 治理 schema 体检（只读；当前仅 --check，不实现破坏性迁移）")
    ap.add_argument("--check", action="store_true",
                    help="只读校验治理 JSON 的 schema 版本与关键字段（当前唯一模式）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省 .）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    if not args.check:
        print("错误：当前只支持 --check（只读 schema 体检），不提供破坏性迁移；"
              "请使用 python scripts/fde_migrate.py --check [--dir .] [--json]",
              file=sys.stderr)
        return 2
    root = Path(args.dir).expanduser().resolve()
    if not root.is_dir():
        print(f"错误：协调仓目录不存在：{root}", file=sys.stderr)
        return 2
    result = check_schema(root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_text(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
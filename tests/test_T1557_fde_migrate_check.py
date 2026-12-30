"""T-1557 判据：scripts/fde_migrate.py --check [--json]（fde.schema.check/v1，只读）。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_migrate.py"

DOC_TMPL = """# Discovery：{group}

> 当前状态：待访谈
> 关联任务组：{group}
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周手工拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏看板演示 | 1 周 |
| 成功标准 | 每周少做 3 次手工核对 | 可感知 |
| 业务负责人签字 | （待签） | 与机读行一致 |
| 当前状态 | 待访谈 | 与机读行一致 |
| 关联任务组 | {group} | 与卡面一致 |
"""


def _write(path: Path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _snapshot(root: Path) -> dict:
    out = {}
    for d in ("discovery", "contracts", "tenants", "proofs"):
        base = root / d
        if base.is_dir():
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    out[p.relative_to(root).as_posix()] = hashlib.sha256(
                        p.read_bytes()).hexdigest()
    return out


def _valid_governance(world, group="g-sc"):
    root = world.hive1
    _write(root / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    assert world.hive("discovery", "sign", group, "--by", "张三", "--role",
                      "负责人").returncode == 0
    _write(root / "proofs" / "test.key", b"schema-check-key\n")
    assert world.hive("discovery", "attest", "sign", group, "--signer", "李四",
                      "--role", "法务", "--key-file", "proofs/test.key").returncode == 0
    assert world.hive("contract", "new", group, "--customer", "客户A",
                      "--contract-no", "HT-001", "--scope", "演示",
                      "--start", "2026-01-01", "--end", "2027-12-31").returncode == 0
    assert world.hive("tenant", "new", "t1", "--name", "租户一",
                      "--series", group).returncode == 0
    return root


def test_check_all_valid_and_readonly(world):
    root = _valid_governance(world)
    before = _snapshot(root)
    p = _run(root, "--check", "--dir", str(root), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.schema.check/v1"
    assert d["ok"] is True and d["checked"] == 4
    assert len(d["items"]) == 4
    for it in d["items"]:
        assert set(it) == {"path", "schema", "ok", "detail"}
        assert it["ok"] is True and it["detail"]
    by_path = {it["path"]: it for it in d["items"]}
    assert by_path["discovery/g-sc.sign.json"]["schema"] == "fde.sign/v1"
    assert by_path["discovery/g-sc.attest.json"]["schema"] == "fde.attest/v1"
    assert by_path["contracts/g-sc.json"]["schema"] == "fde.contract/v1"
    assert by_path["tenants/t1.json"]["schema"] == "fde.tenant/v1"
    # 只读：不改任何文件
    assert _snapshot(root) == before

    pt = _run(root, "--check", "--dir", str(root))
    assert pt.returncode == 0
    assert "fde.schema.check/v1" in pt.stdout and "[OK" in pt.stdout and "通过" in pt.stdout


def test_check_empty_world_ok(world):
    p = _run(world.hive1, "--check", "--dir", str(world.hive1), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d == {"schema": "fde.schema.check/v1", "ok": True, "checked": 0,
                 "items": []}


def test_check_unknown_schema_bad_json_invalid_fields(world):
    root = _valid_governance(world)
    # 未知 schema
    _write(root / "contracts" / "x-unknown.json", json.dumps({
        "schema": "fde.contract/v9", "series": "x-unknown"}, ensure_ascii=False))
    # 坏 JSON
    _write(root / "tenants" / "broken.json", "{not json")
    # invalid 字段（缺 customer/contract_no/scope、日期非法）
    _write(root / "contracts" / "x-bad.json", json.dumps({
        "schema": "fde.contract/v1", "series": "x-bad", "customer": "",
        "contract_no": "", "scope": "", "start": "2026-13-99",
        "end": "2026-01-01", "status": "weird"}, ensure_ascii=False))
    # 租户 invalid（name 空 / series 空列表 / status 非法）
    _write(root / "tenants" / "bad.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "bad", "name": "",
        "series": [], "status": "zzz"}, ensure_ascii=False))
    # 签字链被篡改
    sp = root / "discovery" / "g-sc.sign.json"
    rec = json.loads(sp.read_text(encoding="utf-8"))
    rec["events"][0]["note"] = "被改过"
    sp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    # attest 缺关键字段
    ap = root / "discovery" / "g-sc.attest.json"
    ar = json.loads(ap.read_text(encoding="utf-8"))
    ar["attests"][0].pop("proof_sha256", None)
    ap.write_text(json.dumps(ar, ensure_ascii=False), encoding="utf-8")

    p = _run(root, "--check", "--dir", str(root), "--json")
    assert p.returncode == 1, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["ok"] is False
    assert d["checked"] == 8
    by_path = {it["path"]: it for it in d["items"]}
    assert by_path["contracts/x-unknown.json"]["ok"] is False
    assert "schema" in by_path["contracts/x-unknown.json"]["detail"]
    assert by_path["tenants/broken.json"]["ok"] is False
    assert "JSON" in by_path["tenants/broken.json"]["detail"]
    assert by_path["contracts/x-bad.json"]["ok"] is False
    assert by_path["tenants/bad.json"]["ok"] is False
    assert by_path["discovery/g-sc.sign.json"]["ok"] is False
    assert by_path["discovery/g-sc.attest.json"]["ok"] is False
    assert "proof_sha256" in by_path["discovery/g-sc.attest.json"]["detail"]
    # 合法合同/租户不受影响
    assert by_path["contracts/g-sc.json"]["ok"] is True
    assert by_path["tenants/t1.json"]["ok"] is True

    pt = _run(root, "--check", "--dir", str(root))
    assert pt.returncode == 1
    assert "[FAIL]" in pt.stdout and "未通过" in pt.stdout


def test_only_check_mode_and_bad_dir(world, tmp_path):
    r = _run(world.hive1, "--dir", str(world.hive1))
    assert r.returncode == 2
    assert "--check" in (r.stdout + r.stderr)
    r2 = _run(tmp_path, "--check", "--dir", str(tmp_path / "no-such-dir"))
    assert r2.returncode == 2
    assert "不存在" in (r2.stdout + r2.stderr)
"""T-1550 判据：治理备份与恢复 hive fde backup --out <zip> + fde restore <zip> [--dry-run|--apply] [--force]。"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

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

GROUP = "g-bk"
KEY_BYTES = b"backup-secret-key-do-not-copy\n"


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _setup(world):
    root = world.hive1
    _write(root / "discovery" / f"{GROUP}.md", DOC_TMPL.format(group=GROUP))
    p = world.hive("discovery", "sign", GROUP, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(root / "plans" / f"{GROUP}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n"
           "|---|---|---|---|\n| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    _write(root / "contracts" / f"{GROUP}.json", json.dumps({
        "schema": "fde.contract/v1", "series": GROUP, "customer": "客户A",
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": "2027-12-31", "status": "active"}, ensure_ascii=False, indent=2))
    _write(root / "tenants" / "t1.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
        "series": [GROUP], "status": "active"}, ensure_ascii=False))
    _write(root / "proofs" / f"{GROUP}.hmac.json", json.dumps({"note": "proof"}, ensure_ascii=False))
    _write(root / "proofs" / "secret.key", KEY_BYTES)
    _write(root / "proofs" / "other.pem", b"-----BEGIN FAKE KEY-----\n")
    _write(root / "proofs" / ".env", b"TOKEN=should-not-be-copied\n")


def _backup(world, name="governance-backup.zip"):
    zp = world.root / "backups" / name
    p = world.hive("fde", "backup", "--out", str(zp), "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    return zp, json.loads(p.stdout)


def test_backup_collects_governance_and_skips_keys(world):
    _setup(world)
    zp, d = _backup(world)
    assert zp.is_file()
    assert d["schema"] == "fde.backup/v1" and d["ok"] is True
    assert d["excluded_secrets"] >= 3  # secret.key / other.pem / .env
    with zipfile.ZipFile(zp) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["schema"] == "fde.backup/v1"
        paths = {e["path"] for e in manifest["files"]}
        for need in (f"discovery/{GROUP}.md", f"discovery/{GROUP}.sign.json",
                     f"plans/{GROUP}-plan.md", f"contracts/{GROUP}.json",
                     "tenants/t1.json", f"proofs/{GROUP}.hmac.json"):
            assert need in paths, need
        assert set(names) == paths | {"manifest.json"}
        # 密钥类文件不进备份
        assert not any(n.endswith(".key") or n.endswith(".pem") or n.endswith(".env")
                       for n in names)
        for e in manifest["files"]:
            data = zf.read(e["path"])
            assert hashlib.sha256(data).hexdigest() == e["sha256"]
            assert len(data) == e["bytes"]
        assert d["files"] == len(manifest["files"])
        # key 内容不出现在备份里任何条目
        for n in names:
            assert KEY_BYTES.strip() not in zf.read(n)


def test_restore_dry_run_apply_requires_force_then_restores_bytes(world):
    _setup(world)
    zp, _ = _backup(world)
    root = world.hive1
    orig_doc = (root / "discovery" / f"{GROUP}.md").read_bytes()
    orig_sign = (root / "discovery" / f"{GROUP}.sign.json").read_bytes()
    orig_hmac = (root / "proofs" / f"{GROUP}.hmac.json").read_bytes()
    # 模拟误删 + 内容被改
    (root / "plans" / f"{GROUP}-plan.md").unlink()
    (root / "discovery" / f"{GROUP}.md").write_bytes(orig_doc + b"\n<!-- tampered -->\n")
    (root / "proofs" / f"{GROUP}.hmac.json").write_bytes(b"{}")

    # 1) 默认 dry-run：列出将写文件，不写盘
    p = world.hive("fde", "restore", str(zp), "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.restore/v1" and d["mode"] == "dry-run"
    acts = {r["path"]: r["action"] for r in d["files"]}
    assert acts[f"plans/{GROUP}-plan.md"] == "create"
    assert acts[f"discovery/{GROUP}.md"] == "conflict"
    assert acts[f"proofs/{GROUP}.hmac.json"] == "conflict"
    assert acts["tenants/t1.json"] == "unchanged"
    assert d["written"] == 0
    assert not (root / "plans" / f"{GROUP}-plan.md").exists()
    assert (root / "discovery" / f"{GROUP}.md").read_bytes() != orig_doc

    # 2) --apply 无 --force：覆盖不同内容被拒，exit 1，且一个文件都不写
    p2 = world.hive("fde", "restore", str(zp), "--apply", "--json", check=False)
    assert p2.returncode == 1, p2.stdout + p2.stderr
    d2 = json.loads(p2.stdout)
    assert d2["ok"] is False and d2["mode"] == "apply"
    assert f"discovery/{GROUP}.md" in d2["conflicts"]
    assert d2["written"] == 0
    assert not (root / "plans" / f"{GROUP}-plan.md").exists()
    assert (root / "discovery" / f"{GROUP}.md").read_bytes() != orig_doc

    # 3) --apply --force：按原样字节恢复
    p3 = world.hive("fde", "restore", str(zp), "--apply", "--force",
                    "--json", check=False)
    assert p3.returncode == 0, p3.stdout + p3.stderr
    d3 = json.loads(p3.stdout)
    assert d3["ok"] is True and d3["written"] >= 3
    assert (root / "discovery" / f"{GROUP}.md").read_bytes() == orig_doc
    assert (root / "discovery" / f"{GROUP}.sign.json").read_bytes() == orig_sign
    assert (root / "proofs" / f"{GROUP}.hmac.json").read_bytes() == orig_hmac
    assert (root / "plans" / f"{GROUP}-plan.md").is_file()

    # 签字链按原样恢复：sha 未变，discovery verify 通过
    v = world.hive("discovery", "verify", GROUP, "--json", check=False)
    assert v.returncode == 0, v.stdout + v.stderr
    assert json.loads(v.stdout)["ok"] is True

    # 4) 再恢复一次：全部 unchanged，written=0
    p4 = world.hive("fde", "restore", str(zp), "--apply", "--json", check=False)
    assert p4.returncode == 0, p4.stdout + p4.stderr
    d4 = json.loads(p4.stdout)
    assert d4["ok"] is True and d4["written"] == 0 and d4["conflicts"] == []

    # 文本输出
    pt = world.hive("fde", "restore", str(zp), check=False)
    assert pt.returncode == 0 and "dry-run" in pt.stdout


def _make_zip(path: Path, entries: dict, manifest=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if manifest is not None:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))


def _manifest(paths: dict):
    return {
        "schema": "fde.backup/v1",
        "generated_at": "2026-12-30T00:00:00+08:00",
        "dirs": ["discovery", "plans", "contracts", "tenants", "proofs"],
        "files": [
            {"path": p, "sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)}
            for p, b in paths.items()
        ],
    }


def test_restore_rejects_missing_manifest_traversal_and_bad_hash(world):
    root = world.hive1
    # 1) 缺 manifest
    no_manifest = world.root / "nomani.zip"
    _make_zip(no_manifest, {"discovery/x.md": b"x"})
    r1 = world.hive("fde", "restore", str(no_manifest), "--json", check=False)
    assert r1.returncode != 0
    assert "manifest" in (r1.stdout + r1.stderr).lower()

    # 2) 清单路径穿越 "discovery/../../evil.txt"
    evil_rel = "discovery/../../evil.txt"
    m2 = _manifest({evil_rel: b"evil"})
    z2 = world.root / "traversal1.zip"
    _make_zip(z2, {evil_rel: b"evil"}, m2)
    r2 = world.hive("fde", "restore", str(z2), "--apply", "--force",
                    "--json", check=False)
    assert r2.returncode != 0
    assert "非法" in (r2.stdout + r2.stderr)
    assert not (world.root / "evil.txt").exists()

    # 3) 压缩包里有越界/绝对路径条目
    for bad_name in ("../evil2.txt", "/abs/evil3.txt", "evil4.txt",
                     "proofs/secret.key"):
        z = world.root / ("bad_" + bad_name.replace("/", "_").replace(".", "_") + ".zip")
        _make_zip(z, {bad_name: b"x"}, _manifest({bad_name: b"x"}))
        r = world.hive("fde", "restore", str(z), "--apply", "--force",
                       "--json", check=False)
        assert r.returncode != 0, bad_name
        assert not (world.root / "evil2.txt").exists()
        assert not (root / "proofs" / "secret.key").exists()

    # 4) 备份条目与清单哈希不符
    good_rel = "discovery/g-good.md"
    m4 = _manifest({good_rel: b"original"})
    z4 = world.root / "badhash.zip"
    _make_zip(z4, {good_rel: b"tampered"}, m4)
    r4 = world.hive("fde", "restore", str(z4), "--apply", "--force",
                    "--json", check=False)
    assert r4.returncode != 0
    assert "不符" in (r4.stdout + r4.stderr)
    assert not (root / good_rel).exists()


def test_backup_requires_out_and_restore_requires_zip(world):
    r = world.hive("fde", "backup", check=False)
    assert r.returncode != 0
    r2 = world.hive("fde", "restore", str(world.root / "missing.zip"),
                    check=False)
    assert r2.returncode != 0
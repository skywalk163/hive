"""T-1498 判据：hive fde bundle 打包 + bundle verify 完整性校验。"""

from __future__ import annotations

import json
import zipfile
from datetime import date, timedelta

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


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _setup(world, group):
    _write(world.hive1 / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    assert world.hive("discovery", "sign", group, "--by", "张三", "--role",
                      "负责人").returncode == 0
    _write(world.hive1 / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
           "| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    _write(world.hive1 / "contracts" / f"{group}.json", json.dumps({
        "schema": "fde.contract/v1", "series": group, "customer": "客户A",
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": (date.today() + timedelta(days=90)).isoformat(),
        "status": "active", "deliverables": ["简报"],
    }, ensure_ascii=False, indent=2))
    _write(world.hive1 / "tenants" / "t1.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
        "series": [group], "status": "active"}, ensure_ascii=False))
    _write(world.hive1 / "tenants" / "t2.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t2", "name": "无关租户",
        "series": ["other-group"], "status": "active"}, ensure_ascii=False))
    _write(world.hive1 / "proofs" / "test.key", b"k\n")
    assert world.hive("discovery", "attest", "sign", group, "--signer", "李四",
                      "--role", "法务", "--key-file", "proofs/test.key",
                      "--at", "2026-12-29T09:00:00+08:00").returncode == 0
    _write(world.hive1 / "proofs" / f"{group}.note.txt", "proof note\n")


def _bundle(world, *args, check=False):
    return world.hive("fde", "bundle", *args, check=check)


def test_bundle_then_verify_ok(world):
    _setup(world, "g-b")
    zp = world.root / "dist" / "g-b.zip"
    p = _bundle(world, "g-b", "--out", str(zp))
    assert p.returncode == 0, p.stdout + p.stderr
    assert zp.is_file()
    with zipfile.ZipFile(zp) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["schema"] == "fde.bundle.manifest/v1"
        assert manifest["series"] == "g-b" and manifest["generated_at"]
        paths = {e["path"] for e in manifest["files"]}
        for need in ("discovery/g-b.md", "discovery/g-b.sign.json",
                     "plans/g-b-plan.md", "contracts/g-b.json",
                     "discovery/g-b.attest.json", "tenants/t1.json",
                     "fde-brief.json"):
            assert need in paths, need
        assert "tenants/t2.json" not in paths
        assert any(x.startswith("proofs/g-b.") for x in paths)
        assert all("sha256" in e and "bytes" in e for e in manifest["files"])

    v = world.hive("fde", "bundle", "verify", str(zp), "--json")
    assert v.returncode == 0, v.stdout + v.stderr
    d = json.loads(v.stdout)
    assert d["schema"] == "fde.bundle.verify/v1"
    assert d["ok"] is True and d["mismatch"] == [] and d["missing"] == []
    assert d["files"] == len(manifest["files"])

    # 重打后仍校验一致
    zp2 = world.root / "dist" / "g-b-2.zip"
    assert _bundle(world, "g-b", "--out", str(zp2)).returncode == 0
    v2 = world.hive("fde", "bundle", "verify", str(zp2), "--json")
    assert v2.returncode == 0 and json.loads(v2.stdout)["ok"] is True


def _rewrite_zip(src, dst, mutate):
    with zipfile.ZipFile(src) as zin:
        items = {n: zin.read(n) for n in zin.namelist()}
    mutate(items)
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for n, b in items.items():
            zout.writestr(n, b)


def test_verify_detects_mismatch_and_missing(world):
    _setup(world, "g-t")
    zp = world.root / "g-t.zip"
    assert _bundle(world, "g-t", "--out", str(zp)).returncode == 0

    bad = world.root / "tampered.zip"
    _rewrite_zip(zp, bad, lambda items: items.__setitem__(
        "contracts/g-t.json", items["contracts/g-t.json"] + b" "))
    v = world.hive("fde", "bundle", "verify", str(bad), "--json", check=False)
    assert v.returncode == 1
    d = json.loads(v.stdout)
    assert d["ok"] is False and d["mismatch"] == ["contracts/g-t.json"]
    assert d["missing"] == []

    gone = world.root / "missing.zip"
    _rewrite_zip(zp, gone, lambda items: items.pop("plans/g-t-plan.md"))
    v2 = world.hive("fde", "bundle", "verify", str(gone), "--json", check=False)
    assert v2.returncode == 1
    d2 = json.loads(v2.stdout)
    assert d2["ok"] is False and d2["missing"] == ["plans/g-t-plan.md"]
    assert d2["mismatch"] == []


def test_verify_corrupt_or_no_manifest_errors(world):
    zp = world.root / "garbage.zip"
    _write(zp, b"not a zip")
    r = world.hive("fde", "bundle", "verify", str(zp), check=False)
    assert r.returncode != 0

    nomani = world.root / "nomanifest.zip"
    with zipfile.ZipFile(nomani, "w") as zf:
        zf.writestr("a.txt", b"hi")
    r2 = world.hive("fde", "bundle", "verify", str(nomani), check=False)
    assert r2.returncode != 0


def test_bundle_missing_group_or_out_errors(world):
    r = _bundle(world, "no-such", "--out", str(world.root / "x.zip"))
    assert r.returncode != 0
    _setup(world, "g-e")
    r2 = _bundle(world, "g-e")  # 缺 --out
    assert r2.returncode != 0
"""T-1638：FDE 集成——bundle/backup 带 artifact 指针 + fde_migrate --check 校验指针 schema。

钉住：
1. hive_fde.build_bundle_with_artifacts：bundle 内含 artifacts/*.json 指针并在 manifest
   记 sha256/bytes；二进制（artifacts/big.bin）与坏指针不打包；无 artifacts 目录兼容；
   hive_fde.verify_bundle_with_sig / hive_fde_bundle.verify_bundle 校验通过，篡改指针可检出；
2. hive_fde.backup_governance/restore_governance：备份含合法指针 JSON（不含二进制/坏指针），
   restore dry-run/apply 能原字节恢复指针，冲突需 --force；
3. scripts/fde_migrate.py --check：扫描 artifacts/*.json 校验 hive.artifact/v1 关键字段与
   sha256 形状，坏 pointer schema / 坏 sha / id 与文件名不一致 exit 1；缺 artifacts 目录 exit 0；
4. hive_fde.artifact_pointer_errors / collect_artifact_pointers 关键校验口径。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import hive_fde  # noqa: E402
import hive_fde_bundle  # noqa: E402

MIGRATE = ROOT / "scripts" / "fde_migrate.py"

DOC = """# Discovery：{group}

> 当前状态：已签字
> 关联任务组：{group}
> 业务负责人签字：张三

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 演示 | 原话 |
| 真实问题假设 | 演示 | 问题 |
| 伪需求 / 排除项 | 无 | 至少 1 条 |
| 最小验证实验 | 演示 | 1 周 |
| 成功标准 | 演示 | 可感知 |
| 业务负责人签字 | 张三 | 与机读行一致 |
| 当前状态 | 已签字 | 与机读行一致 |
| 关联任务组 | {group} | 与卡面一致 |
"""


def _pointer(aid="t-1631-dataset-demo", **over):
    data = {
        "schema": "hive.artifact/v1", "id": aid, "task": "T-1631",
        "kind": "dataset", "name": "demo",
        "sha256": "a" * 64, "size": 1048576, "backend": "local",
        "local_path": "/tmp/demo.bin", "remote_ref": None,
        "remote_name": None, "state": "local",
        "created_at": "2026-12-30T20:00:00+08:00", "expires_at": None,
        "note": "样例", "mtime": "2026-12-30T19:59:00+08:00",
    }
    data.update(over)
    return data


def _write(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _make_root(tmp_path: Path, group="g-art", with_artifacts=True) -> Path:
    root = tmp_path / "coord"
    _write(root / "discovery" / f"{group}.md", DOC.format(group=group))
    _write(root / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n"
           "|---|---|---|---|\n| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    if with_artifacts:
        (root / "artifacts").mkdir(parents=True, exist_ok=True)
    return root


def _run_migrate(root: Path, *args):
    return subprocess.run(
        [sys.executable, str(MIGRATE), "--check", "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace")


def test_bundle_with_artifacts_packs_pointers_and_verify_compatible(tmp_path):
    root = _make_root(tmp_path)
    p1 = _pointer("t-1631-dataset-demo")
    p2 = _pointer("t-1637-model-demo", task="T-1637", kind="model",
                  sha256="b" * 64, state="uploaded",
                  remote_ref="openi://model/demo/m/demo.pt")
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(p1, ensure_ascii=False, indent=2))
    _write(root / "artifacts" / "t-1637-model-demo.json", json.dumps(p2))
    _write(root / "artifacts" / "big.bin", b"\x00" * 4096)       # 二进制不打包
    _write(root / "artifacts" / "bad.json", json.dumps({"schema": "other/v9"}))
    out = tmp_path / "dist" / "g-art.zip"
    r = hive_fde.build_bundle_with_artifacts(root, "g-art", out)
    assert r["artifacts"] == 2
    assert sorted(r["artifact_pointers"]) == [
        "artifacts/t-1631-dataset-demo.json",
        "artifacts/t-1637-model-demo.json"]
    assert r["artifact_skipped"] == ["bad.json"]
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        assert "artifacts/t-1631-dataset-demo.json" in names
        assert "artifacts/t-1637-model-demo.json" in names
        assert "artifacts/big.bin" not in names
        assert "artifacts/bad.json" not in names
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["schema"] == "fde.bundle.manifest/v1"
        by_path = {e["path"]: e for e in manifest["files"]}
        for rel in r["artifact_pointers"]:
            data = zf.read(rel)
            assert by_path[rel]["sha256"] == hashlib.sha256(data).hexdigest()
            assert by_path[rel]["bytes"] == len(data)
        assert sorted(manifest["artifact_pointers"]) == sorted(r["artifact_pointers"])
        # 指针 JSON 原样打包，且不含本地二进制内容
        assert json.loads(zf.read("artifacts/t-1631-dataset-demo.json")) == p1
        for n in names:
            assert b"\x00" * 64 not in zf.read(n)
    # fde bundle verify 兼容（带签名校验入口与底层 verify 都通过）
    v = hive_fde.verify_bundle_with_sig(out)
    assert v["ok"] is True and v["mismatch"] == [] and v["missing"] == []
    assert hive_fde_bundle.verify_bundle(out)["ok"] is True


def test_bundle_verify_detects_tampered_pointer(tmp_path):
    root = _make_root(tmp_path)
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(_pointer("t-1631-dataset-demo")))
    out = tmp_path / "bundle.zip"
    assert hive_fde.build_bundle_with_artifacts(root, "g-art", out)["artifacts"] == 1
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(out) as zin:
        items = {n: zin.read(n) for n in zin.namelist()}
    items["artifacts/t-1631-dataset-demo.json"] += b" "
    with zipfile.ZipFile(tampered, "w") as zout:
        for n, b in items.items():
            zout.writestr(n, b)
    v = hive_fde.verify_bundle_with_sig(tampered)
    assert v["ok"] is False
    assert v["mismatch"] == ["artifacts/t-1631-dataset-demo.json"]


def test_bundle_without_artifacts_dir_is_compatible(tmp_path):
    root = _make_root(tmp_path, with_artifacts=False)
    out = tmp_path / "no-art.zip"
    r = hive_fde.build_bundle_with_artifacts(root, "g-art", out)
    assert r["artifacts"] == 0 and r["artifact_pointers"] == []
    with zipfile.ZipFile(out) as zf:
        assert not any(n.startswith("artifacts/") for n in zf.namelist())
    assert hive_fde.verify_bundle_with_sig(out)["ok"] is True


def test_patched_build_bundle_lets_cli_bundle_include_artifacts(tmp_path):
    """`hive fde bundle` 实际调用的 hive_fde_bundle.build_bundle 也已带指针。"""
    root = _make_root(tmp_path)
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(_pointer("t-1631-dataset-demo")))
    assert getattr(hive_fde_bundle, "_hive_artifacts_hooked", False) is True
    out = tmp_path / "cli-path.zip"
    # 与 hive.py cmd_fde 的 bundle 分支完全相同的调用
    r = hive_fde_bundle.build_bundle(root, "g-art", str(out))
    assert r["artifacts"] == 1
    assert r["artifact_pointers"] == ["artifacts/t-1631-dataset-demo.json"]
    with zipfile.ZipFile(out) as zf:
        assert "artifacts/t-1631-dataset-demo.json" in zf.namelist()
        manifest = json.loads(zf.read("manifest.json"))
        assert "artifacts/t-1631-dataset-demo.json" in {
            e["path"] for e in manifest["files"]}
    assert hive_fde.verify_bundle_with_sig(out)["ok"] is True
    # 无 artifacts 目录时原样返回（不破坏旧行为）
    root2 = _make_root(tmp_path / "plain", with_artifacts=False)
    out2 = tmp_path / "plain.zip"
    r2 = hive_fde_bundle.build_bundle(root2, "g-art", str(out2))
    assert r2["artifacts"] == 0
    with zipfile.ZipFile(out2) as zf:
        assert not any(n.startswith("artifacts/") for n in zf.namelist())


def test_backup_and_restore_roundtrip_artifact_pointers(tmp_path):
    root = _make_root(tmp_path)
    ptr = _pointer("t-1631-dataset-demo")
    ptr.setdefault("remote_ref", "openi://dataset/demo/d/demo.bin")
    ptr.setdefault("remote_name", "demo/d")
    ptr.setdefault("uploaded_at", "2026-12-30T20:01:00+08:00")
    ptr_path = root / "artifacts" / "t-1631-dataset-demo.json"
    _write(ptr_path, json.dumps(ptr, ensure_ascii=False, indent=2))
    _write(root / "artifacts" / "big.bin", b"\x01\x02" * 2048)   # 二进制不进备份
    _write(root / "artifacts" / "bad.json", "{not a pointer")      # 坏指针不进备份
    orig_ptr_bytes = ptr_path.read_bytes()
    backup_zip = tmp_path / "backup.zip"
    r = hive_fde.backup_governance(root, backup_zip)
    assert r["schema"] == "fde.backup/v1" and r["ok"] is True
    assert r["artifacts"] == 1 and r["excluded_pointers"] == 1
    with zipfile.ZipFile(backup_zip) as zf:
        names = set(zf.namelist())
        assert "artifacts/t-1631-dataset-demo.json" in names
        assert "artifacts/big.bin" not in names
        assert "artifacts/bad.json" not in names
        assert "plans/g-art-plan.md" in names
        manifest = json.loads(zf.read("manifest.json"))
        by_path = {e["path"]: e for e in manifest["files"]}
        data = zf.read("artifacts/t-1631-dataset-demo.json")
        assert data == orig_ptr_bytes
        assert by_path["artifacts/t-1631-dataset-demo.json"]["sha256"] == \
            hashlib.sha256(data).hexdigest()
    # 误删后 restore：dry-run 只列 create，不写盘
    ptr_path.unlink()
    dry = hive_fde.restore_governance(root, backup_zip, apply=False)
    acts = {row["path"]: row["action"] for row in dry["files"]}
    assert acts["artifacts/t-1631-dataset-demo.json"] == "create"
    assert dry["written"] == 0 and not ptr_path.exists()
    # apply：原字节恢复
    applied = hive_fde.restore_governance(root, backup_zip, apply=True)
    assert applied["ok"] is True and applied["written"] >= 1
    assert ptr_path.read_bytes() == orig_ptr_bytes
    # 指针被改后再 restore：无 --force 拒绝覆盖
    ptr_path.write_bytes(orig_ptr_bytes + b" ")
    blocked = hive_fde.restore_governance(root, backup_zip, apply=True)
    assert blocked["ok"] is False and blocked["needs_force"] is True
    assert "artifacts/t-1631-dataset-demo.json" in blocked["conflicts"]
    forced = hive_fde.restore_governance(root, backup_zip, apply=True, force=True)
    assert forced["ok"] is True
    assert ptr_path.read_bytes() == orig_ptr_bytes


def test_fde_migrate_check_validates_artifact_pointers(tmp_path):
    root = _make_root(tmp_path)
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(_pointer("t-1631-dataset-demo")))
    r = _run_migrate(root, "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.loads(r.stdout)
    assert d["schema"] == "fde.schema.check/v1" and d["ok"] is True
    items = [it for it in d["items"] if it["path"] ==
             "artifacts/t-1631-dataset-demo.json"]
    assert len(items) == 1
    assert items[0]["schema"] == "hive.artifact/v1" and items[0]["ok"] is True
    assert "task=T-1631" in items[0]["detail"]
    # 文本模式也可读
    rt = _run_migrate(root)
    assert rt.returncode == 0 and "hive.artifact/v1" in rt.stdout


def test_fde_migrate_missing_artifacts_dir_is_ok(tmp_path):
    root = _make_root(tmp_path, with_artifacts=False)
    r = _run_migrate(root, "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.loads(r.stdout)
    assert d["ok"] is True and d["checked"] == 0


def test_fde_migrate_bad_pointer_schema_exit1(tmp_path):
    root = _make_root(tmp_path)
    # 1) 坏 sha 形状
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(_pointer("t-1631-dataset-demo", sha256="xyz")))
    r = _run_migrate(root, "--json")
    assert r.returncode == 1
    d = json.loads(r.stdout)
    assert d["ok"] is False
    it = [x for x in d["items"] if x["path"] == "artifacts/t-1631-dataset-demo.json"][0]
    assert it["ok"] is False and "sha256" in it["detail"]
    # 2) 缺字段 / 未知 schema
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps({"schema": "hive.artifact/v0", "id": "t-1631-dataset-demo"}))
    r2 = _run_migrate(root, "--json")
    assert r2.returncode == 1
    it2 = [x for x in json.loads(r2.stdout)["items"]
           if x["path"] == "artifacts/t-1631-dataset-demo.json"][0]
    assert it2["ok"] is False and "schema" in it2["detail"]
    # 3) id 与文件名不一致
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(_pointer("t-1631-dataset-other")))
    r3 = _run_migrate(root, "--json")
    assert r3.returncode == 1
    it3 = [x for x in json.loads(r3.stdout)["items"]
           if x["path"] == "artifacts/t-1631-dataset-demo.json"][0]
    assert it3["ok"] is False and "不一致" in it3["detail"]
    # 4) 坏 JSON
    _write(root / "artifacts" / "t-1631-dataset-demo.json", "{broken")
    r4 = _run_migrate(root, "--json")
    assert r4.returncode == 1
    assert json.loads(r4.stdout)["ok"] is False


def test_artifact_pointer_errors_and_collect_helper(tmp_path):
    assert hive_fde.artifact_pointer_errors(_pointer()) == []
    errs_bool_size = hive_fde.artifact_pointer_errors(_pointer(size=True))
    assert any("size" in e for e in errs_bool_size)
    assert any("kind" in e for e in
               hive_fde.artifact_pointer_errors(_pointer(kind="other")))
    assert any("state" in e for e in
               hive_fde.artifact_pointer_errors(_pointer(state="weird")))
    assert any("created_at" in e for e in
               hive_fde.artifact_pointer_errors(_pointer(created_at="bad")))
    assert any("sha256" in e for e in
               hive_fde.artifact_pointer_errors(_pointer(sha256="F" * 64)))
    root = tmp_path / "r"
    _write(root / "artifacts" / "t-1631-dataset-demo.json",
           json.dumps(_pointer()))
    _write(root / "artifacts" / "notes.txt", "not json")
    _write(root / "artifacts" / "broken.json", "{oops")
    _write(root / "artifacts" / "sub.json", json.dumps(_pointer("t-1631-dataset-x")))
    # 子目录里的不算（只收顶层）
    _write(root / "artifacts" / "nested" / "t-1631-dataset-n.json",
           json.dumps(_pointer("t-1631-dataset-n")))
    pointers, skipped = hive_fde.collect_artifact_pointers(root)
    assert sorted(pointers) == [
        "artifacts/sub.json", "artifacts/t-1631-dataset-demo.json"]
    assert skipped == ["broken.json"]

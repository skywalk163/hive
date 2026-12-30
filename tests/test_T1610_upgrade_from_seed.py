"""T-1610：scripts/upgrade_from_seed.py 用 seed 安全升级系统代码、不覆盖 live 数据。

钉住：
1. 默认 dry-run 只列新增/更新，不写目标任何文件；
2. --apply 更新系统代码/docs/tests/scripts/模板，目标用户 tasks/results/inbox/
   discovery/plans/contracts/tenants/proofs 原样保留（逐字节不变），写 .hive/upgrade.json；
3. 支持 zip seed；
4. manifest sha256/size 不一致（损坏/二进制异常）直接拒绝；
5. 拒绝 zip 路径穿越 / 未登记文件 / manifest 非法路径；
6. 上次升级后被本地修改的系统文件：默认冲突拒绝，--force 才覆盖。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "upgrade_from_seed.py"

USER_FILES = {
    "tasks/T-1234.md": "---\nid: T-1234\ntitle: user task\n---\nbody\n",
    "results/T-1234.json": '{"task": "T-1234", "status": "done"}',
    "inbox/doubao-mac/T-1234.md": "dispatch\n",
    "discovery/fde-user.md": "# user discovery\n",
    "plans/user-plan.md": "# user plan\n",
    "contracts/user.json": '{"user": true}',
    "tenants/user.json": '{"tenant": "user"}',
    "proofs/user.txt": "proof",
    "agents/user.json": '{"name": "user"}',
}


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_seed(seed_dir: Path, files: dict[str, str | bytes], version: str = "1.0.0") -> Path:
    seed_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for rel, content in sorted(files.items()):
        data = content.encode("utf-8") if isinstance(content, str) else content
        p = seed_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        entries.append({"path": rel, "sha256": _sha(data), "size": len(data)})
    manifest = {
        "schema": "hive.seed.manifest/v1",
        "tool": "scripts/make_seed.py",
        "hive_version": version,
        "python_version": "3.x",
        "total_files": len(entries),
        "total_bytes": sum(e["size"] for e in entries),
        "files": entries,
    }
    (seed_dir / "seed-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    return seed_dir


def _old_files() -> dict[str, str]:
    return {
        "hive.py": 'VERSION = "1.0.0"\n',
        "hive_init.py": "# init v1\n",
        "README.md": "# hive v1\n",
        "discovery/_template.md": "template v1\n",
        "tasks/.gitkeep": "",
    }


def _new_files() -> dict[str, str]:
    return {
        "hive.py": 'VERSION = "2.0.0"\n',
        "hive_init.py": "# init v2\n",
        "README.md": "# hive v1\n",
        "discovery/_template.md": "template v2\n",
        "tasks/.gitkeep": "",
        "scripts/upgrade_from_seed.py": "# new script\n",
        "docs/new-guide.md": "# new docs\n",
        "tests/test_new.py": "def test_new():\n    assert True\n",
    }


def _make_target(tmp: Path) -> Path:
    ws = tmp / "ws"
    _write_seed(ws, _old_files(), "1.0.0")
    for rel, content in USER_FILES.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    (ws / ".hive").mkdir(exist_ok=True)
    (ws / ".hive" / "workspace.json").write_text(
        json.dumps({"schema": "hive.workspace/v1", "kind": "seed"}), encoding="utf-8")
    return ws


def _snapshot_user(ws: Path) -> dict[str, bytes]:
    return {rel: (ws / rel).read_bytes() for rel in USER_FILES}


def test_dry_run_lists_only_and_writes_nothing(tmp_path):
    seed = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    ws = _make_target(tmp_path)
    before = {p.relative_to(ws).as_posix(): p.read_bytes()
              for p in ws.rglob("*") if p.is_file()}
    r = _run(str(seed), "--target", str(ws), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["mode"] == "dry-run"
    assert "docs/new-guide.md" in res["added"]
    assert "scripts/upgrade_from_seed.py" in res["added"]
    assert "hive.py" in res["updated"]
    assert "discovery/_template.md" in res["updated"]
    assert res["unchanged"] >= 1  # README.md 相同
    after = {p.relative_to(ws).as_posix(): p.read_bytes()
             for p in ws.rglob("*") if p.is_file()}
    assert before == after
    assert not (ws / ".hive" / "upgrade.json").exists()


def test_apply_updates_system_and_preserves_live_data(tmp_path):
    seed = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    ws = _make_target(tmp_path)
    user_before = _snapshot_user(ws)
    r = _run(str(seed), "--target", str(ws), "--apply", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["mode"] == "apply"
    assert (ws / "hive.py").read_text(encoding="utf-8") == 'VERSION = "2.0.0"\n'
    assert (ws / "hive_init.py").read_text(encoding="utf-8") == "# init v2\n"
    assert (ws / "discovery" / "_template.md").read_text(encoding="utf-8") == "template v2\n"
    assert (ws / "docs" / "new-guide.md").exists()
    assert (ws / "scripts" / "upgrade_from_seed.py").exists()
    assert (ws / "tests" / "test_new.py").exists()
    # live 用户数据原样保留
    assert _snapshot_user(ws) == user_before
    # 升级记录
    rec = json.loads((ws / ".hive" / "upgrade.json").read_text(encoding="utf-8"))
    assert rec["schema"] == "hive.upgrade/v1"
    assert rec["last"]["seed_hive_version"] == "2.0.0"
    assert rec["files"]["hive.py"] == _sha(b'VERSION = "2.0.0"\n')
    assert rec["files"]["docs/new-guide.md"]


def test_apply_from_zip_seed(tmp_path):
    seed = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    zp = tmp_path / "seed2.zip"
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(seed.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(seed).as_posix())
    shutil.rmtree(seed)
    ws = _make_target(tmp_path)
    user_before = _snapshot_user(ws)
    r = _run(str(zp), "--target", str(ws), "--apply", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (ws / "hive.py").read_text(encoding="utf-8") == 'VERSION = "2.0.0"\n'
    assert _snapshot_user(ws) == user_before


def test_rejects_corrupted_seed_manifest_hash(tmp_path):
    seed = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    (seed / "hive.py").write_text('VERSION = "evil"\n', encoding="utf-8")
    ws = _make_target(tmp_path)
    before = (ws / "hive.py").read_text(encoding="utf-8")
    r = _run(str(seed), "--target", str(ws), "--apply", "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    assert res["ok"] is False and res["stage"] == "load_seed"
    assert "sha256" in res["error"] or "size" in res["error"]
    assert (ws / "hive.py").read_text(encoding="utf-8") == before


def test_rejects_extra_unlisted_file_in_seed(tmp_path):
    seed = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    (seed / "sneaky.txt").write_text("extra", encoding="utf-8")
    ws = _make_target(tmp_path)
    r = _run(str(seed), "--target", str(ws), "--apply", "--json")
    assert r.returncode != 0
    assert "未登记" in json.loads(r.stdout)["error"]


def test_rejects_zip_path_traversal(tmp_path):
    zp = tmp_path / "evil.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("../evil.txt", "pwn")
        zf.writestr("seed-manifest.json", json.dumps({"files": []}))
    ws = _make_target(tmp_path)
    r = _run(str(zp), "--target", str(ws), "--apply", "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    assert res["ok"] is False
    assert not (tmp_path / "evil.txt").exists()


def test_rejects_manifest_path_traversal(tmp_path):
    seed = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    m = json.loads((seed / "seed-manifest.json").read_text(encoding="utf-8"))
    m["files"].append({"path": "../escape.txt", "sha256": "0" * 64, "size": 0})
    (seed / "seed-manifest.json").write_text(json.dumps(m), encoding="utf-8")
    ws = _make_target(tmp_path)
    r = _run(str(seed), "--target", str(ws), "--apply", "--json")
    assert r.returncode != 0
    assert "非法" in json.loads(r.stdout)["error"]


def test_local_modified_system_file_needs_force(tmp_path):
    seed2 = _write_seed(tmp_path / "seed2", _new_files(), "2.0.0")
    ws = _make_target(tmp_path)
    assert _run(str(seed2), "--target", str(ws), "--apply").returncode == 0
    # 本地修改 hive.py（升级后）
    (ws / "hive.py").write_text('VERSION = "2.0.0-local-edit"\n', encoding="utf-8")
    files3 = _new_files()
    files3["hive.py"] = 'VERSION = "3.0.0"\n'
    seed3 = _write_seed(tmp_path / "seed3", files3, "3.0.0")
    # 默认：冲突拒绝，不覆盖本地修改
    r = _run(str(seed3), "--target", str(ws), "--apply", "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    assert res["ok"] is False
    assert any(c["code"] == "local_modified" and c["path"] == "hive.py"
               for c in res["conflicts"])
    assert "local-edit" in (ws / "hive.py").read_text(encoding="utf-8")
    # --force 才覆盖
    r2 = _run(str(seed3), "--target", str(ws), "--apply", "--force", "--json")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    res2 = json.loads(r2.stdout)
    assert res2["ok"] is True
    assert "hive.py" in res2["forced"]
    assert (ws / "hive.py").read_text(encoding="utf-8") == 'VERSION = "3.0.0"\n'
    # 用户 live 数据仍在
    assert _snapshot_user(ws) == {k: v.encode("utf-8") for k, v in USER_FILES.items()}

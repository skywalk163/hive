"""T-1607：scripts/make_seed.py 干净种子构建。

钉住：
1. 排除 live 运行数据（tasks/results/inbox/drafts/discovery/plans/contracts/
   tenants/proofs/agents 非模板文件）、.hive、缓存、密钥/token 文件（.env/*.key 等）；
2. 保留模板 _template.md 与系统代码/docs/tests/examples；
3. seed-manifest.json 含文件列表 + sha256 + 大小 + 工具版本，无墙钟时间，可复现；
4. --verify 对伪造 live 卡 / 正文 token 各自报错，且不打印命中明文；
5. --format zip 可复现（重复构建字节一致，成员时间固定 1980-01-01）。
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
SCRIPT = ROOT / "scripts" / "make_seed.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _make_repo(tmp: Path, with_secret: bool = False) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    (repo / "hive.py").write_text('VERSION = "9.9.99"\n', encoding="utf-8")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    shutil.copy2(SCRIPT, repo / "scripts" / "make_seed.py")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n",
                                              encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
    (repo / "examples").mkdir()
    (repo / "examples" / "ex1.md").write_text("example\n", encoding="utf-8")
    # live 数据
    (repo / "tasks" / "sub").mkdir(parents=True)
    (repo / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\n", encoding="utf-8")
    (repo / "tasks" / "sub" / "T-9998.md").write_text("live\n", encoding="utf-8")
    (repo / "tasks" / "_template.md").write_text("template\n", encoding="utf-8")
    for d in ("results", "inbox", "drafts", "contracts", "tenants", "proofs", "agents"):
        (repo / d).mkdir()
    (repo / "results" / "T-9999.json").write_text("{}", encoding="utf-8")
    (repo / "inbox" / "a.md").write_text("dispatch", encoding="utf-8")
    (repo / "drafts" / "T-1.md").write_text("draft", encoding="utf-8")
    (repo / "contracts" / "fde-x.json").write_text("{}", encoding="utf-8")
    (repo / "tenants" / "t.json").write_text("{}", encoding="utf-8")
    (repo / "proofs" / "pilot-demo.key").write_text("demo-key-not-secret\n", encoding="utf-8")
    (repo / "agents" / "a.json").write_text("{}", encoding="utf-8")
    (repo / "discovery").mkdir()
    (repo / "discovery" / "_template.md").write_text("template\n", encoding="utf-8")
    (repo / "discovery" / "fde-x.md").write_text("live discovery\n", encoding="utf-8")
    (repo / "plans").mkdir()
    (repo / "plans" / "_template.md").write_text("template\n", encoding="utf-8")
    # 运行/缓存/密钥
    (repo / ".hive").mkdir()
    (repo / ".hive" / "workspace.json").write_text("{}", encoding="utf-8")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "x.pyc").write_bytes(b"\x00\x01")
    (repo / ".git").write_text("gitdir: /tmp/fake-worktree-gitdir\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "config.json").write_text('{"token": "x"}', encoding="utf-8")
    (repo / "certs").mkdir()
    (repo / "certs" / "server.key").write_text("dummy", encoding="utf-8")
    if with_secret:
        fake_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        (repo / "docs" / "leak.md").write_text(f"token={fake_token}\n", encoding="utf-8")
    return repo


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_make_seed_dir_excludes_live_and_keeps_system(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "seed"
    r = _run("--repo", str(repo), "--out", str(out), "--format", "dir", "--verify", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["verify"]["ok"] is True
    # live 全排除
    for rel in ("tasks/T-9999.md", "tasks/sub/T-9998.md", "results/T-9999.json",
                "inbox/a.md", "drafts/T-1.md", "contracts/fde-x.json",
                "tenants/t.json", "proofs/pilot-demo.key", "agents/a.json",
                "discovery/fde-x.md", ".hive/workspace.json", ".env",
                "config.json", "certs/server.key", ".git"):
        assert not (out / rel).exists(), rel
    assert not (out / "__pycache__").exists()
    # 系统文件与模板保留
    for rel in ("hive.py", "README.md", "scripts/make_seed.py", "tests/test_x.py",
                "docs/guide.md", "examples/ex1.md", "tasks/_template.md",
                "discovery/_template.md", "plans/_template.md"):
        assert (out / rel).exists(), rel
    # 空数据目录仍存在（带 .gitkeep）
    for d in ("results", "inbox", "drafts", "contracts", "tenants", "proofs", "agents"):
        assert (out / d).is_dir() and (out / d / ".gitkeep").exists(), d


def test_manifest_fields_and_hashes(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "seed"
    r = _run("--repo", str(repo), "--out", str(out), "--format", "dir", "--verify", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    m = json.loads((out / "seed-manifest.json").read_text(encoding="utf-8"))
    assert m["schema"] == "hive.seed.manifest/v1"
    assert m["hive_version"] == "9.9.99"
    assert m["python_version"]
    assert "generated_at" not in m and "created_at" not in m
    paths = [e["path"] for e in m["files"]]
    assert paths == sorted(paths)
    assert len(paths) == m["total_files"] == len(set(paths))
    assert "seed-manifest.json" not in paths
    for e in m["files"]:
        p = out / e["path"]
        assert p.is_file(), e["path"]
        assert p.stat().st_size == e["size"]
        assert _sha(p) == e["sha256"]
    assert m["total_bytes"] == sum(e["size"] for e in m["files"])


def test_manifest_reproducible(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "seed"
    assert _run("--repo", str(repo), "--out", str(out), "--verify").returncode == 0
    m1 = (out / "seed-manifest.json").read_bytes()
    # 再构建一次到同一输出目录（旧 seed 产物可被替换），字节一致
    r2 = _run("--repo", str(repo), "--out", str(out), "--verify")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    m2 = (out / "seed-manifest.json").read_bytes()
    assert m1 == m2


def test_verify_catches_secret_content_without_echo(tmp_path):
    repo = _make_repo(tmp_path, with_secret=True)
    out = tmp_path / "seed"
    r = _run("--repo", str(repo), "--out", str(out), "--format", "dir", "--verify", "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    assert res["ok"] is False
    codes = [i["code"] for i in res["verify"]["issues"]]
    assert any(c.startswith("secret_content") for c in codes), codes
    assert "A1b2C3d4E5f6G7h8I9j0K1l2M3n4" not in r.stdout + r.stderr
    assert not (out / "hive.py").exists(), "校验失败不应落最终产物"


def test_verify_catches_live_card_in_system_area(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "scripts" / "T-7777.md").write_text("---\nid: T-7777\n---\n", encoding="utf-8")
    out = tmp_path / "seed"
    r = _run("--repo", str(repo), "--out", str(out), "--format", "dir", "--verify", "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    codes = [i["code"] for i in res["verify"]["issues"]]
    assert "live_task_card" in codes, codes


def test_zip_format_reproducible(tmp_path):
    repo = _make_repo(tmp_path)
    z1, z2 = tmp_path / "a.zip", tmp_path / "b.zip"
    r1 = _run("--repo", str(repo), "--out", str(z1), "--verify", "--json")
    r2 = _run("--repo", str(repo), "--out", str(z2), "--verify", "--json")
    assert r1.returncode == 0 and r2.returncode == 0, r1.stdout + r2.stderr
    assert json.loads(r1.stdout)["format"] == "zip"
    assert z1.read_bytes() == z2.read_bytes(), "zip 应可复现（字节一致）"
    with zipfile.ZipFile(z1) as zf:
        names = zf.namelist()
        assert "seed-manifest.json" in names
        assert "hive.py" in names
        assert "tasks/T-9999.md" not in names
        assert not any("T-9999" in n for n in names)
        assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in zf.infolist())

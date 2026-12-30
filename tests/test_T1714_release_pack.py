# -*- coding: utf-8 -*-
"""T-1714 验收：scripts/release_pack.py（seed zip + seed_audit + RELEASE.json）。

全部在临时目录运行：断言 zip 内无 live T-xxxx/results/密钥、RELEASE.json
字段/哈希正确、clean workspace、仓库内输出被拒绝、审计失败 exit 1 不声称成功。
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_pack.py"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60)


def _make_repo(base: Path, version: str = "0.17.01", *, git: bool = False) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "hive.py").write_bytes(f'VERSION = "{version}"\n'.encode("utf-8"))
    (base / "pyproject.toml").write_bytes(
        ("[project]\nname = \"hive\"\nversion = \"" + version + "\"\n").encode("utf-8"))
    (base / "CHANGELOG.md").write_bytes(
        ("# Changelog\n\n## " + version + "\n\n### Added\n- test entry\n").encode("utf-8"))
    (base / "README.md").write_bytes(b"# temp hive\n")
    # live 运行数据与密钥文件夹具：都应被 make_seed 排除，不得进入 zip
    (base / "tasks").mkdir(exist_ok=True)
    (base / "tasks" / "T-9999.md").write_bytes(b"# live card\n")
    (base / "results").mkdir(exist_ok=True)
    (base / "results" / "T-9999.json").write_bytes(b'{"task":"T-9999"}\n')
    (base / "proofs").mkdir(exist_ok=True)
    (base / "proofs" / "pilot-demo.key").write_bytes(b"demo key not a secret\n")
    (base / ".env").write_bytes(b"DEMO_ONLY=1\n")
    if git:
        assert _git(base, "init", "-q").returncode == 0
        assert _git(base, "config", "user.email", "t@example.com").returncode == 0
        assert _git(base, "config", "user.name", "tester").returncode == 0
        assert _git(base, "add", "-A").returncode == 0
        assert _git(base, "commit", "-q", "-m", "init").returncode == 0
    return base


def _run(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout)


def test_pack_builds_clean_zip_and_release_manifest(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    out = tmp_path / "release-out"
    p = _run("--out", str(out), "--dir", str(repo), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)

    zip_path = out / "hive-seed-0.17.01.zip"
    release_path = out / "RELEASE.json"
    assert zip_path.is_file() and release_path.is_file()
    rel = json.loads(release_path.read_text(encoding="utf-8"))
    assert rel == data, "stdout --json 应与 RELEASE.json 一致"

    assert rel["schema"] == "hive.release.pack/v1"
    assert rel["tool_version"] == "0.17.01"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}",
                        rel["created_at"])
    assert isinstance(rel["source_commit"], str) and rel["source_commit"]
    assert rel["seed_zip"] == "hive-seed-0.17.01.zip"
    assert rel["sha256"] == hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert rel["size"] == zip_path.stat().st_size
    assert isinstance(rel["file_count"], int) and rel["file_count"] > 0
    assert rel["seed_audit"]["ok"] is True
    assert isinstance(rel["seed_audit"]["checked"], int) and rel["seed_audit"]["checked"] > 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        assert rel["file_count"] == len(names)
        assert "seed-manifest.json" in names
        assert "hive.py" in names and "README.md" in names
        # 无 live 任务卡 / results / 密钥
        for n in names:
            assert not re.search(r"(^|/)T-\d{4,}\.md$", n), f"zip 含 live 任务卡：{n}"
            assert not n.startswith("results/") or n == "results/.gitkeep", f"zip 含 results：{n}"
            assert not n.startswith("tasks/") or n.endswith(".gitkeep"), f"zip 含 tasks：{n}"
            assert not n.endswith(".key") and not Path(n).name.startswith(".env"), f"zip 含密钥：{n}"
        manifest = json.loads(zf.read("seed-manifest.json").decode("utf-8"))
        assert manifest["schema"] == "hive.seed.manifest/v1"
        listed = {e["path"] for e in manifest["files"]}
        for n in names:
            if n != "seed-manifest.json":
                assert n in listed, f"zip 内文件未登记 manifest：{n}"


def test_clean_workspace_and_source_commit(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo-git", git=True)
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert head
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    out = tmp_path / "out-git"
    p = _run("--out", str(out), "--dir", str(repo), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    rel = json.loads((out / "RELEASE.json").read_text(encoding="utf-8"))
    assert rel["source_commit"] == head
    # 输出目录在仓外：仓库工作区保持干净
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert not any((repo / x).exists() for x in ("RELEASE.json", "hive-seed-0.17.01.zip"))


def test_out_inside_repo_rejected(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    for bad_out in (repo, repo / "release-out", repo / "sub" / "out"):
        p = _run("--out", str(bad_out), "--dir", str(repo))
        assert p.returncode == 2, (bad_out, p.returncode, p.stdout, p.stderr)
        assert "仓库外" in (p.stderr or "")
        assert not bad_out.exists() or bad_out == repo
        if bad_out != repo:
            assert not bad_out.exists()


def test_audit_failure_exit1_and_no_success_claim(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo-fail")
    out = tmp_path / "out-fail"
    # 先成功一次，留下旧 RELEASE.json，验证后续失败会清掉旧成功清单
    p0 = _run("--out", str(out), "--dir", str(repo), "--json")
    assert p0.returncode == 0
    assert (out / "RELEASE.json").is_file()

    # 根目录放带本机绝对路径的文件：make_seed 构建通过，seed_audit --strict 判 warning 失败
    (repo / "leak.txt").write_bytes(
        (str(Path.home()) + "/private-note.txt\n").encode("utf-8"))
    p = _run("--out", str(out), "--dir", str(repo), "--json")
    assert p.returncode == 1, p.stdout + p.stderr
    assert not (out / "RELEASE.json").exists(), "审计失败不得保留/写出成功清单"
    assert not (out / "hive-seed-0.17.01.zip").exists(), "审计失败应清理本次 zip"
    d = json.loads(p.stdout)
    assert d["ok"] is False
    assert d["seed_audit"]["ok"] is False
    assert "审计失败" in d["error"]


def test_bad_dir_arg_exit2(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    p = _run("--out", str(tmp_path / "out"), "--dir", str(tmp_path / "missing"))
    assert p.returncode == 2
    p2 = _run("--dir", str(repo))
    assert p2.returncode == 2

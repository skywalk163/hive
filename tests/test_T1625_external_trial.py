# -*- coding: utf-8 -*-
"""T-1625 验收：hive external trial 在临时 clone 应用补丁/bundle 并跑卡面 verify。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import external_relay as relay  # noqa: E402


def _git(cwd, *args, check=True):
    return subprocess.run(["git"] + list(args), cwd=str(cwd), capture_output=True,
                          text=True, check=check)


def _zip_patch(patch_text: str, name="change.patch") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, patch_text.encode("utf-8"))
    return buf.getvalue()


def _zip_bundle(bundle_bytes: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("submission.bundle", bundle_bytes)
    return buf.getvalue()


def _write_card(hive_dir, card_id, *, base="main", paths=("allowed.txt",),
                verify=("grep -q FIXED allowed.txt",), repo="demo"):
    d = hive_dir / "tasks" / "demo"
    d.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"id: {card_id}",
        "title: external trial demo",
        f"repo: {repo}",
    ]
    if base is not None:
        lines.append(f"base: {base}")
    lines.append("paths:")
    for p in paths:
        lines.append(f"  - {p}")
    lines.append("verify:")
    for v in verify:
        lines.append(f"  - {v}")
    lines.append("---")
    lines.append("# demo card for external trial")
    (d / f"{card_id}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _init_repo(tmp_path):
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    (repo / "allowed.txt").write_text("BASE\n", encoding="utf-8")
    (repo / "evil.txt").write_text("ORIGINAL\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _make_patch(repo, tmp_path, *, path="allowed.txt", content="FIXED\n",
                branch="main"):
    clone = tmp_path / ("patch-clone-" + str(abs(hash((path, content, branch))) % 100000))
    if clone.exists():
        shutil.rmtree(clone)
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    _git(clone, "checkout", "-q", branch)
    (clone / path).write_text(content, encoding="utf-8")
    return _git(clone, "diff").stdout


def _make_bundle(repo, tmp_path, *, path="allowed.txt", content="FIXED\n"):
    clone = tmp_path / "bundle-clone"
    if clone.exists():
        shutil.rmtree(clone)
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    _git(clone, "checkout", "-q", "-b", "external-change", "main")
    (clone / path).write_text(content, encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "external change")
    bundle = tmp_path / ("bundle-" + str(abs(hash(content)) % 100000) + ".bundle")
    _git(clone, "bundle", "create", str(bundle), "main..HEAD")
    return bundle.read_bytes()


def _import_submission(hive_dir, sid, data, *, card_id="T-9001", base="main",
                       bundle_type="patch"):
    manifest = {
        "schema": "hiveteam.agent.submission/v1",
        "submission_id": sid, "card_id": card_id, "agent_id": "agent-ext",
        "base": base, "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data), "message": "trial submission",
        "bundle_type": bundle_type, "status": "pending_review",
    }
    relay.import_submission(hive_dir, manifest, data, source="test")
    return manifest


def _run_cli(hive_dir, args, extra_env=None):
    env = os.environ.copy()
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(ROOT / "hive.py"), "--dir", str(hive_dir),
         "external"] + list(args),
        capture_output=True, text=True, cwd=str(ROOT), env=env, timeout=60)


def _snapshot_repo(repo):
    return {
        "head": _git(repo, "rev-parse", "HEAD").stdout.strip(),
        "status": _git(repo, "status", "--porcelain").stdout,
        "allowed": (repo / "allowed.txt").read_text(encoding="utf-8"),
    }


def test_trial_patch_success_cleanup_keep_and_no_main_write(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001")
    patch = _make_patch(repo, tmp_path)
    data = _zip_patch(patch)
    sid = "sub_555555550001"
    _import_submission(hive_dir, sid, data)
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 0, r.stderr + r.stdout
    res = json.loads(r.stdout)
    assert res["schema"] == "external.trial/v1"
    assert res["ok"] is True and res["submission_id"] == sid
    assert res["card"] == "T-9001" and res["base"] == "main"
    assert res["changed_files"] == ["allowed.txt"]
    assert len(res["verify"]) == 1 and res["verify"][0]["code"] == 0
    assert res["worktree"] == ""
    assert _snapshot_repo(repo) == before
    # --keep 保留临时 worktree，应用结果可见；主仓仍不变
    r2 = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--keep", "--json"])
    assert r2.returncode == 0
    res2 = json.loads(r2.stdout)
    wt = Path(res2["worktree"])
    assert wt.is_dir() and (wt / "allowed.txt").read_text(encoding="utf-8") == "FIXED\n"
    shutil.rmtree(wt.parent, ignore_errors=True)
    assert _snapshot_repo(repo) == before
    # 不传 --repo，用 HIVE_REPO_<NAME> 解析卡面 repo=demo
    r3 = _run_cli(hive_dir, ["trial", sid, "--json"],
                  extra_env={"HIVE_REPO_DEMO": str(repo)})
    assert r3.returncode == 0 and json.loads(r3.stdout)["ok"] is True


def test_trial_bundle_success(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001")
    bundle = _make_bundle(repo, tmp_path)
    data = _zip_bundle(bundle)
    sid = "sub_555555550002"
    _import_submission(hive_dir, sid, data, bundle_type="git_bundle")
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 0, r.stderr + r.stdout
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["changed_files"] == ["allowed.txt"]
    assert res["verify"][0]["code"] == 0
    assert _snapshot_repo(repo) == before


def test_trial_verify_failure_returns_ok_false_and_cleans(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001")
    patch = _make_patch(repo, tmp_path, content="BROKEN\n")
    data = _zip_patch(patch)
    sid = "sub_555555550003"
    _import_submission(hive_dir, sid, data)
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert res["schema"] == "external.trial/v1" and res["ok"] is False
    assert res["verify"][0]["code"] != 0
    assert res["worktree"] == ""
    assert _snapshot_repo(repo) == before


def test_trial_conflict_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001")
    patch = _make_patch(repo, tmp_path, content="FIXED\n", branch="main")
    # 主仓 main 前进：allowed.txt 已变化，旧补丁上下文冲突
    (repo / "allowed.txt").write_text("CHANGED-BY-OTHER\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "diverge")
    before = _snapshot_repo(repo)
    data = _zip_patch(patch)
    sid = "sub_555555550004"
    _import_submission(hive_dir, sid, data)
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1
    assert "补丁无法应用" in r.stderr or "冲突" in r.stderr
    assert r.stdout.strip() == ""
    assert _snapshot_repo(repo) == before


def test_trial_out_of_scope_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", paths=("allowed.txt",))
    patch = _make_patch(repo, tmp_path, path="evil.txt", content="HACKED\n")
    data = _zip_patch(patch)
    sid = "sub_555555550005"
    _import_submission(hive_dir, sid, data)
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1
    assert "越界" in r.stderr
    assert _snapshot_repo(repo) == before


def test_trial_base_missing_and_mismatch(tmp_path):
    repo = _init_repo(tmp_path)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", base="main")
    _write_card(hive_dir, "T-9002", base=None)
    patch = _make_patch(repo, tmp_path)
    data = _zip_patch(patch)
    sid_missing = "sub_555555550006"
    _import_submission(hive_dir, sid_missing, data, card_id="T-9002",
                       base="no-such-base")
    r = _run_cli(hive_dir, ["trial", sid_missing, "--repo", str(repo), "--json"])
    assert r.returncode == 1 and "base 不存在" in r.stderr
    sid_mismatch = "sub_555555550007"
    _import_submission(hive_dir, sid_mismatch, data, card_id="T-9001",
                       base="other-branch")
    r2 = _run_cli(hive_dir, ["trial", sid_mismatch, "--repo", str(repo), "--json"])
    assert r2.returncode == 1 and "base 不匹配" in r2.stderr
    # 卡不存在
    sid_nocard = "sub_555555550008"
    _import_submission(hive_dir, sid_nocard, data, card_id="T-9999")
    r3 = _run_cli(hive_dir, ["trial", sid_nocard, "--repo", str(repo), "--json"])
    assert r3.returncode == 1 and "任务卡不存在" in r3.stderr


def test_trial_unsafe_payloads_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001")
    # 1) 没有 bundle/patch 的普通 zip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", b"hello")
    sid1 = "sub_555555550009"
    _import_submission(hive_dir, sid1, buf.getvalue())
    r = _run_cli(hive_dir, ["trial", sid1, "--repo", str(repo), "--json"])
    assert r.returncode == 1 and "未找到 git bundle 或 unified patch" in r.stderr

    # 2) 导入后替换为符号链接 zip（更新 metadata 使完整性和校验通过）
    sid2 = "sub_555555550010"
    good = _zip_patch(_make_patch(repo, tmp_path))
    _import_submission(hive_dir, sid2, good)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zi = zipfile.ZipInfo("link.patch")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"allowed.txt")
    link_zip = buf.getvalue()
    _replace_submission_zip(hive_dir, sid2, link_zip)
    r2 = _run_cli(hive_dir, ["trial", sid2, "--repo", str(repo), "--json"])
    assert r2.returncode == 1 and "符号链接" in r2.stderr

    # 3) 超大文件（> 20MB）
    sid3 = "sub_555555550011"
    _import_submission(hive_dir, sid3, good)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.patch", b"0" * (21 * 1024 * 1024))
    huge_zip = buf.getvalue()
    _replace_submission_zip(hive_dir, sid3, huge_zip)
    r3 = _run_cli(hive_dir, ["trial", sid3, "--repo", str(repo), "--json"])
    assert r3.returncode == 1 and "过大" in r3.stderr


def _replace_submission_zip(hive_dir, sid, data):
    target = hive_dir / "inbox" / "external" / sid
    (target / "submission.zip").write_bytes(data)
    mp = target / "metadata.json"
    meta = json.loads(mp.read_text(encoding="utf-8"))
    meta["sha256"] = hashlib.sha256(data).hexdigest()
    meta["size"] = len(data)
    mp.write_text(json.dumps(meta), encoding="utf-8")

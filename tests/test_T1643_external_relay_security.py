# -*- coding: utf-8 -*-
"""T-1643 验收：Hive external 提交安全（zip 穿越/bomb/恶意 bundle/patch/base 隔离）。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import warnings
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import external_relay as relay  # noqa: E402


def _git(cwd, *args, check=True):
    proc = subprocess.run(["git"] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, timeout=60)
    if check and proc.returncode != 0:
        raise AssertionError("git %s failed: %s\n%s" % (
            " ".join(args), proc.stdout, proc.stderr))
    return proc


def _zip_entries(entries):
    """entries: [(name, data, mode_or_None)] → zip bytes（可构造重复条目/特殊模式）。"""
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data, mode in entries:
                zi = zipfile.ZipInfo(name)
                if mode is not None:
                    zi.external_attr = (mode & 0xFFFF) << 16
                zi.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(zi, data)
    return buf.getvalue()


def _zip_bytes(payload=b"x"):
    return _zip_entries([("change.patch", payload, stat.S_IFREG | 0o644)])


def _manifest(sid, data, *, card_id="T-9001", base="main", **over):
    m = {
        "schema": "hiveteam.agent.submission/v1",
        "submission_id": sid, "card_id": card_id, "agent_id": "agent-ext",
        "base": base, "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data), "message": "security test",
        "bundle_type": "patch", "status": "pending_review",
    }
    m.update(over)
    return m


def _write_pair(src: Path, sid: str, data: bytes, manifest: dict = None):
    src.mkdir(parents=True, exist_ok=True)
    (src / (sid + ".zip")).write_bytes(data)
    (src / (sid + ".json")).write_text(
        json.dumps(manifest if manifest is not None else _manifest(sid, data)),
        encoding="utf-8")


def _import_submission(hive_dir, sid, data, **kw):
    relay.import_submission(hive_dir, _manifest(sid, data, **kw), data, source="test")


def _write_card(hive_dir, card_id, *, base="main", paths=("allowed.txt",),
                verify=("grep -q FIXED allowed.txt",), repo="demo"):
    d = Path(hive_dir) / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {card_id}", f"title: {card_id} demo", f"repo: {repo}"]
    if base is not None:
        lines.append(f"base: {base}")
    lines.append("paths:")
    for p in paths:
        lines.append(f"  - {p}")
    lines.append("verify:")
    for v in verify:
        lines.append(f"  - {v}")
    lines.append("---")
    lines.append("# demo card")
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


def _make_patch(repo, tmp_path, *, path="allowed.txt", content="FIXED\n"):
    clone = tmp_path / ("patch-clone-" + str(abs(hash((path, content))) % 100000))
    if clone.exists():
        shutil.rmtree(clone)
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    target = clone / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return _git(clone, "diff").stdout


def _snapshot_repo(repo):
    return {
        "head": _git(repo, "rev-parse", "HEAD").stdout.strip(),
        "status": _git(repo, "status", "--porcelain").stdout,
        "allowed": (repo / "allowed.txt").read_text(encoding="utf-8"),
        "evil": (repo / "evil.txt").read_text(encoding="utf-8"),
    }


def _run_cli(hive_dir, args, extra_env=None):
    env = os.environ.copy()
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(ROOT / "hive.py"), "--dir", str(hive_dir),
         "external"] + list(args),
        capture_output=True, text=True, cwd=str(ROOT), env=env, timeout=60)


def _assert_no_inbox_written(hive_dir, sid):
    root = Path(hive_dir) / "inbox" / "external"
    assert not (root / sid).exists()
    if root.exists():
        assert not [p for p in root.iterdir() if p.name.startswith(".tmp-")]


# --------------------------------------------------------------------------- #
# zip 基线：条目数 / 解压大小（env 可配）/ 特殊条目
# --------------------------------------------------------------------------- #
def test_zip_limits_env_configurable_and_bomb_rejected(tmp_path, monkeypatch):
    for key in ("HIVE_EXTERNAL_MAX_ENTRIES", "HIVE_EXTERNAL_MAX_UNCOMPRESSED"):
        monkeypatch.delenv(key, raising=False)
    assert relay._zip_limits() == (2000, 20 * 1024 * 1024)
    # 非法 env 回退缺省
    monkeypatch.setenv("HIVE_EXTERNAL_MAX_ENTRIES", "not-a-number")
    assert relay._zip_limits()[0] == 2000
    monkeypatch.delenv("HIVE_EXTERNAL_MAX_ENTRIES", raising=False)

    # 条目数：env=3 时 4 项拒绝、3 项通过
    monkeypatch.setenv("HIVE_EXTERNAL_MAX_ENTRIES", "3")
    four = _zip_entries([(f"f{i}.patch", b"x", None) for i in range(4)])
    with pytest.raises(relay.RelayError) as e:
        relay.validate_zip(four)
    assert "条目数超过上限" in str(e.value)
    three = _zip_entries([(f"f{i}.patch", b"x", None) for i in range(3)])
    assert relay.validate_zip(three)["entries"] == 3
    monkeypatch.delenv("HIVE_EXTERNAL_MAX_ENTRIES", raising=False)

    # 解压总大小：压缩包很小但解压超限（zip bomb 形态），env=4096
    monkeypatch.setenv("HIVE_EXTERNAL_MAX_UNCOMPRESSED", "4096")
    bomb = _zip_entries([
        ("a.patch", b"0" * 3000, None),
        ("b.patch", b"0" * 3000, None),
    ])
    assert len(bomb) < 4096  # 压缩后很小，靠解压上限拦住
    with pytest.raises(relay.RelayError) as e2:
        relay.validate_zip(bomb)
    assert "解压总大小超限" in str(e2.value)
    single = _zip_entries([("huge.patch", b"0" * 5000, None)])
    with pytest.raises(relay.RelayError) as e3:
        relay.validate_zip(single)
    assert "单文件解压大小过大" in str(e3.value)

    # 恶意包经 pull_from_dir 导入：非零失败且不落任何文件
    hive_dir = tmp_path / "hive"
    src = tmp_path / "export"
    sid = "sub_164300000001"
    _write_pair(src, sid, bomb, _manifest(sid, bomb))
    with pytest.raises(relay.RelayError):
        relay.pull_from_dir(hive_dir, src)
    _assert_no_inbox_written(hive_dir, sid)


@pytest.mark.parametrize("entries,keyword", [
    ([("/etc/passwd", b"x", None)], "路径穿越或绝对路径"),
    ([("C:\\Windows\\evil.txt", b"x", None)], "路径穿越或绝对路径"),
    ([("../evil.py", b"x", None)], "路径穿越或绝对路径"),
    ([("a/../../evil.py", b"x", None)], "路径穿越或绝对路径"),
    ([("link.patch", b"allowed.txt", stat.S_IFLNK | 0o777)], "符号链接"),
    ([("fifo.patch", b"x", stat.S_IFIFO | 0o644)], "设备或特殊文件"),
    ([("chr.patch", b"x", stat.S_IFCHR | 0o600)], "设备或特殊文件"),
])
def test_zip_rejects_unsafe_entries(tmp_path, entries, keyword):
    hive_dir = tmp_path / "hive"
    data = _zip_entries(entries)
    sid = "sub_164300000010"
    with pytest.raises(relay.RelayError) as e:
        relay.import_submission(hive_dir, _manifest(sid, data), data, source="test")
    assert keyword in str(e.value)
    _assert_no_inbox_written(hive_dir, sid)


def test_zip_rejects_duplicate_paths(tmp_path):
    hive_dir = tmp_path / "hive"
    # 完全重复路径
    dup = _zip_entries([("change.patch", b"one", None),
                        ("change.patch", b"two", None)])
    sid1 = "sub_164300000011"
    with pytest.raises(relay.RelayError) as e1:
        relay.import_submission(hive_dir, _manifest(sid1, dup), dup, source="test")
    assert "重复路径" in str(e1.value)
    _assert_no_inbox_written(hive_dir, sid1)
    # 大小写不同但同一路径（大小写不敏感文件系统上会互相覆盖）
    dup2 = _zip_entries([("Change.patch", b"one", None),
                         ("change.patch", b"two", None)])
    sid2 = "sub_164300000012"
    with pytest.raises(relay.RelayError) as e2:
        relay.import_submission(hive_dir, _manifest(sid2, dup2), dup2, source="test")
    assert "重复路径" in str(e2.value)
    _assert_no_inbox_written(hive_dir, sid2)


# --------------------------------------------------------------------------- #
# patch：拒绝 .git / 仓库外 / 绝对路径 / 符号链接逃逸
# --------------------------------------------------------------------------- #
def test_parse_patch_paths_rejects_dotgit_outside_and_absolute():
    dotgit = ("diff --git a/.git/config b/.git/config\n"
              "--- a/.git/config\n+++ b/.git/config\n@@ -0,0 +1 @@\n+x\n")
    with pytest.raises(relay.RelayError) as e1:
        relay._parse_patch_paths(dotgit)
    assert ".git" in str(e1.value)
    with pytest.raises(relay.RelayError) as e2:
        relay._parse_patch_paths("diff --git a/../outside.txt b/../outside.txt\n"
                                 "--- a/../outside.txt\n+++ b/../outside.txt\n")
    assert "越界" in str(e2.value) or "绝对路径" in str(e2.value)
    with pytest.raises(relay.RelayError) as e3:
        relay._parse_patch_paths("--- /etc/passwd\n+++ /etc/passwd\n")
    assert "越界" in str(e3.value) or "绝对路径" in str(e3.value)
    # 正常路径通过
    ok = ("diff --git a/allowed.txt b/allowed.txt\n"
          "--- a/allowed.txt\n+++ b/allowed.txt\n@@ -1 +1 @@\n-BASE\n+FIXED\n")
    assert relay._parse_patch_paths(ok) == {"allowed.txt"}


def test_trial_patch_dotgit_and_outside_rejected_no_files(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", paths=("allowed.txt", ".git/hooks/pre-commit"))

    dotgit_patch = (
        "diff --git a/.git/hooks/pre-commit b/.git/hooks/pre-commit\n"
        "new file mode 100755\n"
        "--- /dev/null\n"
        "+++ b/.git/hooks/pre-commit\n"
        "@@ -0,0 +1,2 @@\n"
        "+#!/bin/sh\n"
        "+touch pwned\n")
    sid1 = "sub_164300000020"
    _import_submission(hive_dir, sid1, _zip_entries([("evil.patch", dotgit_patch.encode(), None)]))
    r1 = _run_cli(hive_dir, ["trial", sid1, "--repo", str(repo), "--json"])
    assert r1.returncode == 1 and ".git" in r1.stderr
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()
    assert not (tmp_path / "pwned").exists()
    assert _snapshot_repo(repo) == before

    outside_patch = (
        "diff --git a/../outside.txt b/../outside.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/../outside.txt\n"
        "@@ -0,0 +1 @@\n"
        "+PWNED\n")
    sid2 = "sub_164300000021"
    _import_submission(hive_dir, sid2, _zip_entries([("evil.patch", outside_patch.encode(), None)]))
    r2 = _run_cli(hive_dir, ["trial", sid2, "--repo", str(repo), "--json"])
    assert r2.returncode == 1 and ("越界" in r2.stderr or "绝对路径" in r2.stderr)
    assert not (tmp_path / "outside.txt").exists()
    assert _snapshot_repo(repo) == before


@pytest.mark.skipif(os.name == "nt", reason="Windows 建符号链接需要额外权限")
def test_trial_patch_symlink_escape_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(repo / "link"))
    _git(repo, "add", "link")
    _git(repo, "commit", "-q", "-m", "add symlink dir")
    before = _snapshot_repo(repo)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", paths=("link/evil.txt",))
    patch = (
        "diff --git a/link/evil.txt b/link/evil.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/link/evil.txt\n"
        "@@ -0,0 +1 @@\n"
        "+PWNED\n")
    sid = "sub_164300000022"
    _import_submission(hive_dir, sid, _zip_entries([("evil.patch", patch.encode(), None)]))
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1 and "符号链接" in r.stderr
    assert not (outside / "evil.txt").exists()
    assert _snapshot_repo(repo) == before


# --------------------------------------------------------------------------- #
# bundle：拒绝符号链接改动与 .git 路径
# --------------------------------------------------------------------------- #
def test_validate_repo_relpath_rejects_dotgit_and_escape():
    for bad in (".git/config", "sub/.git/hooks/pre-commit", ".GIT/x",
                "../x", "/abs/x", "C:/x", "a/../b", "file:stream"):
        with pytest.raises(relay.RelayError):
            relay._validate_repo_relpath(bad)
    assert relay._validate_repo_relpath("./allowed.txt") == "allowed.txt"


@pytest.mark.skipif(os.name == "nt", reason="Windows 建符号链接需要额外权限")
def test_trial_bundle_symlink_change_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    clone = tmp_path / "bundle-clone"
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    _git(clone, "checkout", "-q", "-b", "external-change", "main")
    os.symlink("/etc/hosts", str(clone / "linkout"))
    _git(clone, "add", "linkout")
    _git(clone, "commit", "-q", "-m", "add symlink")
    bundle = tmp_path / "symlink.bundle"
    _git(clone, "bundle", "create", str(bundle), "main..HEAD")
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", paths=("linkout",))
    sid = "sub_164300000030"
    data = _zip_entries([("submission.bundle", bundle.read_bytes(), None)])
    _import_submission(hive_dir, sid, data, bundle_type="git_bundle")
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1 and "符号链接" in r.stderr
    assert _snapshot_repo(repo) == before


def test_trial_bundle_dotgit_path_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    before = _snapshot_repo(repo)
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=str(repo),
                          input="#!/bin/sh\ntouch pwned\n", capture_output=True,
                          text=True, check=True).stdout.strip()
    t1 = subprocess.run(["git", "mktree"], cwd=str(repo),
                        input=f"100644 blob {blob}\thook.sh\n",
                        capture_output=True, text=True, check=True).stdout.strip()
    t2 = subprocess.run(["git", "mktree"], cwd=str(repo),
                        input=f"040000 tree {t1}\t.git\n",
                        capture_output=True, text=True, check=True).stdout.strip()
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    commit = subprocess.run(["git", "commit-tree", t2, "-p", head],
                            cwd=str(repo), input="malicious",
                            capture_output=True, text=True, check=True).stdout.strip()
    _git(repo, "update-ref", "refs/heads/evil-git", commit)
    bundle = tmp_path / "dotgit.bundle"
    _git(repo, "bundle", "create", str(bundle), "main..evil-git")
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", paths=(".git",))
    sid = "sub_164300000031"
    data = _zip_entries([("submission.bundle", bundle.read_bytes(), None)])
    _import_submission(hive_dir, sid, data, bundle_type="git_bundle")
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1 and ".git" in r.stderr
    assert not (repo / ".git" / "hook.sh").exists()
    assert _snapshot_repo(repo) == before


# --------------------------------------------------------------------------- #
# base：必须存在且是卡面允许 base 分支的祖先
# --------------------------------------------------------------------------- #
def test_base_must_exist_and_be_ancestor_of_card_base(tmp_path):
    repo = _init_repo(tmp_path)
    c1 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.txt").write_text("SIDE\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "side commit")
    side_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    (repo / "main2.txt").write_text("MAIN2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "main commit 2")
    before = _snapshot_repo(repo)

    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9001", base="main", paths=("allowed.txt",))
    patch = _make_patch(repo, tmp_path)
    data = _zip_entries([("change.patch", patch.encode(), None)])

    # c1 是 main 的祖先：允许（旧实现只做字符串相等会误拒）
    sid_ok = "sub_164300000040"
    _import_submission(hive_dir, sid_ok, data, base=c1)
    r_ok = _run_cli(hive_dir, ["trial", sid_ok, "--repo", str(repo), "--json"])
    assert r_ok.returncode == 0, r_ok.stderr + r_ok.stdout
    res = json.loads(r_ok.stdout)
    assert res["ok"] is True and res["base"] == c1
    assert _snapshot_repo(repo) == before

    # side 分支提交不是 main 祖先：拒绝
    sid_side = "sub_164300000041"
    _import_submission(hive_dir, sid_side, data, base=side_sha)
    r_side = _run_cli(hive_dir, ["trial", sid_side, "--repo", str(repo), "--json"])
    assert r_side.returncode == 1 and "base 不匹配" in r_side.stderr
    assert _snapshot_repo(repo) == before

    # 不存在的 base：拒绝
    sid_missing = "sub_164300000042"
    _import_submission(hive_dir, sid_missing, data, base="0" * 40)
    r_missing = _run_cli(hive_dir, ["trial", sid_missing, "--repo", str(repo), "--json"])
    assert r_missing.returncode == 1 and "base 不存在" in r_missing.stderr


# --------------------------------------------------------------------------- #
# 错误信息脱敏
# --------------------------------------------------------------------------- #
def test_redaction_helpers_and_error_outputs(tmp_path):
    assert "ghp_" not in relay._redact("token ghp_" + "a" * 24)
    assert "sk-" not in relay._redact("key sk-" + "b" * 16)
    assert "supersecret" not in relay._redact("Authorization: Bearer supersecret")
    red = relay._redact("failed at /Users/alice/secret/repo/file.txt and C:\\Users\\bob\\x")
    assert "/Users/alice" not in red and "C:\\Users\\bob" not in red
    assert "<path>" in red

    # base 中塞入 token 样式：报错不得回显
    repo = _init_repo(tmp_path)
    hive_dir = tmp_path / "hive"
    _write_card(hive_dir, "T-9002", base=None, paths=("allowed.txt",))
    token_like = "ghp_" + "C" * 28
    patch = _make_patch(repo, tmp_path)
    data = _zip_entries([("change.patch", patch.encode(), None)])
    sid = "sub_164300000050"
    _import_submission(hive_dir, sid, data, card_id="T-9002", base=token_like)
    r = _run_cli(hive_dir, ["trial", sid, "--repo", str(repo), "--json"])
    assert r.returncode == 1 and "base 不存在" in r.stderr
    assert token_like not in r.stderr and token_like not in r.stdout
    assert "***" in r.stderr

    # 直接调用：非 git 仓库路径也不能泄露绝对路径
    not_git = tmp_path / "not-a-repo"
    not_git.mkdir()
    with pytest.raises(relay.RelayError) as e:
        relay.trial_submission(hive_dir, sid, repo_path=not_git,
                               card={"id": "T-9002", "base": None, "paths": []})
    assert str(tmp_path) not in str(e.value) and "<path>" in str(e.value)

    # verify 输出的绝对路径同样脱敏
    hive_dir2 = tmp_path / "hive2"
    _write_card(hive_dir2, "T-9003", base="main", paths=("allowed.txt",),
                verify=("pwd && false",))
    good = _zip_entries([("change.patch", patch.encode(), None)])
    sid2 = "sub_164300000051"
    _import_submission(hive_dir2, sid2, good, card_id="T-9003")
    r2 = _run_cli(hive_dir2, ["trial", sid2, "--repo", str(repo), "--json"])
    assert r2.returncode == 1
    res = json.loads(r2.stdout)
    tail = res["verify"][0]["tail"]
    assert str(tmp_path) not in tail and "<path>" in tail

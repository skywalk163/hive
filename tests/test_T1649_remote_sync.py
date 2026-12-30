# -*- coding: utf-8 -*-
"""T-1649 验收：hive remotes status/sync 多远端 main 对齐。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(cwd, *args, check=True):
    p = subprocess.run(["git"] + list(args), cwd=str(cwd), capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=60)
    if check and p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{p.stdout}\n{p.stderr}")
    return p


def _init_git_dir(path: Path, bare=False):
    path.mkdir(parents=True, exist_ok=True)
    args = ["init", "-q", "-b", "main"] + (["--bare"] if bare else [])
    _git(path, *args)
    if not bare:
        _git(path, "config", "user.email", "t@example.com")
        _git(path, "config", "user.name", "tester")


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"commit {name}")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _head_of_bare(bare: Path) -> str:
    p = _git(bare.parent, "--git-dir", str(bare), "rev-parse",
             "refs/heads/main", check=False)
    return p.stdout.strip() if p.returncode == 0 else ""


def _setup(tmp_path):
    repo = tmp_path / "repo"
    _init_git_dir(repo)
    c1 = _commit(repo, "base.txt", "v1\n")
    remotes = {}
    for name in ("origin", "github", "gitcode"):
        bare = tmp_path / "remotes" / f"{name}.git"
        _init_git_dir(bare, bare=True)
        _git(repo, "remote", "add", name, str(bare))
        _git(repo, "push", "-q", name, "main")
        remotes[name] = bare
    return repo, remotes, c1


def _run(*args, env=None):
    e = os.environ.copy()
    e["PYTHONIOENCODING"] = "utf-8"
    e["PYTHONUTF8"] = "1"
    e.pop("HIVE_NET_TIMEOUT", None)
    if env:
        e.update(env)
    return subprocess.run(
        [sys.executable, str(ROOT / "hive.py"), "remotes", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(ROOT), env=e, timeout=120)


def test_status_dry_run_and_apply_selective_fast_forward(tmp_path):
    repo, remotes, c1 = _setup(tmp_path)

    # 初始全对齐
    r0 = _run("status", "--dir", str(repo), "--json")
    assert r0.returncode == 0, r0.stdout + r0.stderr
    res0 = json.loads(r0.stdout)
    assert res0["schema"] == "hive.remotes/v1"
    assert res0["ok"] is True
    assert res0["repo"] == str(repo.resolve())
    assert res0["local"] == {"branch": "main", "sha": c1}
    assert res0["dry_run"] is True and res0["applied"] == []
    assert len(res0["remotes"]) == 3
    for e in res0["remotes"]:
        assert e["sha"] == c1 and e["ahead"] == 0 and e["behind"] == 0
        assert e["syncable"] is False and e["state"] == "aligned"
        assert e["ref"] == "refs/heads/main"
    assert all("对齐" in h for h in res0["hints"])

    # 本地前进 1 个提交；gitcode 远端另行分叉 1 个提交
    c2 = _commit(repo, "local.txt", "v2\n")
    div_clone = tmp_path / "div-clone"
    _git(tmp_path, "clone", "-q", str(remotes["gitcode"]), str(div_clone))
    _git(div_clone, "config", "user.email", "t@example.com")
    _git(div_clone, "config", "user.name", "tester")
    c3 = _commit(div_clone, "remote-div.txt", "v3\n")
    _git(div_clone, "push", "-q", "origin", "main")
    assert _head_of_bare(remotes["gitcode"]) == c3

    # status 只读：dry-run、不推送
    r1 = _run("status", "--dir", str(repo), "--json")
    assert r1.returncode == 0, r1.stdout + r1.stderr
    res1 = json.loads(r1.stdout)
    assert res1["local"]["sha"] == c2
    by_name = {e["name"]: e for e in res1["remotes"]}
    for name in ("origin", "github"):
        e = by_name[name]
        assert e["sha"] == c1 and e["ahead"] == 1 and e["behind"] == 0
        assert e["syncable"] is True and e["state"] == "ahead"
    e_div = by_name["gitcode"]
    assert e_div["sha"] == c3 and e_div["ahead"] == 1 and e_div["behind"] == 1
    assert e_div["syncable"] is False and e_div["state"] == "diverged"
    assert any("可安全快进" in h for h in res1["hints"])
    assert any("分叉" in h for h in res1["hints"])
    for name in ("origin", "github", "gitcode"):
        assert _head_of_bare(remotes[name]) == (c3 if name == "gitcode" else c1)

    # sync 默认 dry-run：不改任何远端
    r_dry = _run("sync", "--dir", str(repo), "--json")
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    res_dry = json.loads(r_dry.stdout)
    assert res_dry["dry_run"] is True and res_dry["applied"] == []
    assert _head_of_bare(remotes["origin"]) == c1
    assert _head_of_bare(remotes["github"]) == c1

    # sync --apply：仅快进推送 origin/github；分叉的 gitcode 不动
    r_apply = _run("sync", "--dir", str(repo), "--apply", "--json")
    assert r_apply.returncode == 0, r_apply.stdout + r_apply.stderr
    res_apply = json.loads(r_apply.stdout)
    assert res_apply["ok"] is True and res_apply["dry_run"] is False
    applied = {a["remote"]: a for a in res_apply["applied"]}
    assert set(applied) == {"origin", "github"}
    for name, a in applied.items():
        assert a["action"] == "push" and a["ok"] is True
        assert a["before"] == c1 and a["after"] == c2
    assert _head_of_bare(remotes["origin"]) == c2
    assert _head_of_bare(remotes["github"]) == c2
    assert _head_of_bare(remotes["gitcode"]) == c3
    after_by = {e["name"]: e for e in res_apply["remotes"]}
    assert after_by["origin"]["state"] == "aligned" and after_by["origin"]["sha"] == c2
    assert after_by["gitcode"]["state"] == "diverged" and after_by["gitcode"]["syncable"] is False

    # 再次 apply 幂等：没有可推送远端
    r_again = _run("sync", "--dir", str(repo), "--apply", "--json")
    assert r_again.returncode == 0
    res_again = json.loads(r_again.stdout)
    assert res_again["applied"] == []
    assert _head_of_bare(remotes["gitcode"]) == c3

    # 纯文本输出可读
    r_txt = _run("status", "--dir", str(repo))
    assert r_txt.returncode == 0
    assert "local=main@" in r_txt.stdout and "hint:" in r_txt.stdout


def test_local_behind_remote_is_never_pushed(tmp_path):
    repo, remotes, c1 = _setup(tmp_path)
    # 只让 origin 前进：克隆 origin 提交并推回
    clone = tmp_path / "ahead-clone"
    _git(tmp_path, "clone", "-q", str(remotes["origin"]), str(clone))
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "tester")
    c2 = _commit(clone, "remote-ahead.txt", "ahead\n")
    _git(clone, "push", "-q", "origin", "main")
    assert _head_of_bare(remotes["origin"]) == c2

    r = _run("status", "--dir", str(repo), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    e = {x["name"]: x for x in res["remotes"]}["origin"]
    assert e["sha"] == c2 and e["ahead"] == 0 and e["behind"] == 1
    assert e["syncable"] is False and e["state"] == "behind"
    assert any("领先本地" in h for h in res["hints"])

    # sync --apply 不得反向覆盖远端（必须快进，不允许 force）
    r2 = _run("sync", "--dir", str(repo), "--apply", "--json")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    res2 = json.loads(r2.stdout)
    assert res2["applied"] == []
    assert _head_of_bare(remotes["origin"]) == c2
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == c1


def test_repo_name_mapping_env_and_errors(tmp_path):
    repo, _remotes, c1 = _setup(tmp_path)
    for name in ("hive", "hiveteam", "lightmem", "lightharness"):
        env = {"HIVE_REPO_" + name.upper(): str(repo)}
        r = _run("status", "--repo", name, "--json", env=env)
        assert r.returncode == 0, (name, r.stdout + r.stderr)
        res = json.loads(r.stdout)
        assert res["repo"] == str(repo.resolve())
        assert res["repo_name"] == name
        assert res["local"]["sha"] == c1

    # 坏路径 / 非 git 目录：非零退出且提示明确
    notgit = tmp_path / "notgit"
    notgit.mkdir()
    r_bad = _run("status", "--dir", str(notgit))
    assert r_bad.returncode != 0
    assert "不是 git 仓库" in r_bad.stderr

    # 没有 remote 的仓库：ok、空列表、hints 提示未配置
    solo = tmp_path / "solo"
    _init_git_dir(solo)
    _commit(solo, "a.txt", "a\n")
    r_solo = _run("status", "--dir", str(solo), "--json")
    assert r_solo.returncode == 0, r_solo.stdout + r_solo.stderr
    res_solo = json.loads(r_solo.stdout)
    assert res_solo["ok"] is True and res_solo["remotes"] == []
    assert any("未配置" in h for h in res_solo["hints"])

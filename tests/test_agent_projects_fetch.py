"""T-0604：agent 绑 projects + 组内稀疏 fetch + work 循环项目过滤。

判据（卡面要求）：
  * 只绑 stream-workbench 的 agent fetch 后看不到 default 卡的 claim/res/status
    远端引用，但看得到自己项目的引用；HIVE_FETCH_ALL / --all-projects 两组都在；
  * refspec fetch 失败时只回退一次全量，并打印告警；
  * 没有 projects 字段的 agent 仍只见/可领全部 default 卡（回归第一优先）；
  * 跨项目 assign 被拒并说明原因；跨项目依赖显式告警，不当成无依赖；
  * agent show / 集群心跳上报 projects。

测试只用 Python + git 命令，不依赖 head/grep/awk/!/$() 等 POSIX shell 判据，
Windows 与 FreeBSD 上均可运行。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive as H  # noqa: E402
from hive import DEFAULT_PROJECT  # noqa: E402
from hive_compat import no_window_kwargs  # noqa: E402

PROJECT = "stream-workbench"
DEFAULT_CARD = "T-0001"
PROJECT_CARD = "T-0002"


def _git(args, cwd=None, check=True, env=None):
    proc = subprocess.run(
        ["git", *[str(a) for a in args]],
        cwd=str(cwd) if cwd is not None else None, text=True,
        capture_output=True, encoding="utf-8", errors="replace",
        env=env or os.environ.copy(), **no_window_kwargs())
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} 失败({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc


@pytest.fixture()
def coord(tmp_path):
    """git init --bare 造协调仓：两组 claim/res/status 分支各一条。"""
    bare = tmp_path / "coord.git"
    _git(["init", "--bare", "-b", "main", bare])
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "-b", "main", seed])
    (seed / "README.md").write_text("hive coord\n", encoding="utf-8")
    identity = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }
    _git(["add", "-A"], seed, env=identity)
    _git(["commit", "-m", "init"], seed, env=identity)
    _git(["remote", "add", "origin", bare], seed)
    _git(["push", "-u", "origin", "main"], seed)
    for kind in ("claim", "res", "status"):
        for name in (f"{kind}/{DEFAULT_CARD}", f"{kind}/{PROJECT}/{PROJECT_CARD}"):
            _git(["branch", name], seed)
            _git(["push", "origin", name], seed)
    worker = tmp_path / "worker"
    _git(["clone", "-q", bare, worker])
    return SimpleNamespace(bare=bare, seed=seed, worker=worker)


def _refs(repo, pattern="refs/remotes/origin/"):
    return set(_git(["for-each-ref", "--format=%(refname)", pattern], repo).stdout.split())


# -- 1. 稀疏 fetch ----------------------------------------------------------- #

def test_sparse_fetch_only_keeps_bound_project(coord):
    h = H.Hive(coord.worker)
    h.fetch(projects=[PROJECT])
    refs = _refs(coord.worker)
    assert f"refs/remotes/origin/claim/{PROJECT}/{PROJECT_CARD}" in refs
    assert f"refs/remotes/origin/res/{PROJECT}/{PROJECT_CARD}" in refs
    assert f"refs/remotes/origin/status/{PROJECT}/{PROJECT_CARD}" in refs
    # 默认组没加入：连远端跟踪引用都不能留（不只是业务层看不见）。
    assert f"refs/remotes/origin/claim/{DEFAULT_CARD}" not in refs
    assert f"refs/remotes/origin/res/{DEFAULT_CARD}" not in refs
    assert f"refs/remotes/origin/status/{DEFAULT_CARD}" not in refs
    assert "refs/remotes/origin/main" in refs

    # 切回默认组：只留平坦命名空间，别组的子命名空间不留。
    h.fetch(projects=[DEFAULT_PROJECT])
    refs = _refs(coord.worker)
    assert f"refs/remotes/origin/claim/{DEFAULT_CARD}" in refs
    assert f"refs/remotes/origin/claim/{PROJECT}/{PROJECT_CARD}" not in refs


def test_all_projects_env_and_flag(coord, monkeypatch):
    h = H.Hive(coord.worker)
    monkeypatch.setenv("HIVE_FETCH_ALL", "1")
    h.fetch(projects=[PROJECT])
    refs = _refs(coord.worker)
    assert f"refs/remotes/origin/claim/{DEFAULT_CARD}" in refs
    assert f"refs/remotes/origin/claim/{PROJECT}/{PROJECT_CARD}" in refs

    # 显式参数（CLI 的 --all-projects 会翻译成这个参数/环境变量）同样全量。
    monkeypatch.delenv("HIVE_FETCH_ALL", raising=False)
    h.fetch(projects=[PROJECT], all_projects=True)
    refs = _refs(coord.worker)
    assert f"refs/remotes/origin/res/{DEFAULT_CARD}" in refs
    assert f"refs/remotes/origin/res/{PROJECT}/{PROJECT_CARD}" in refs


def test_refspec_failure_falls_back_once_with_warning(coord, monkeypatch, capsys):
    calls = []

    def fake_git_net(args, cwd, check=True, input=None):
        calls.append([str(a) for a in args])
        if any(f"refs/heads/claim/{PROJECT}/*" in a for a in calls[-1]):
            raise H.HiveError("fatal: refspec pattern unsupported")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(H, "git_net", fake_git_net)
    H.Hive(coord.worker).fetch(projects=[PROJECT])
    assert len(calls) == 2, calls
    assert any(f"refs/heads/claim/{PROJECT}/*" in a for a in calls[0])
    assert any(a == "+refs/heads/*:refs/remotes/origin/*" for a in calls[1])
    err = capsys.readouterr().err
    assert "稀疏 fetch 失败" in err and "回退一次全量" in err


def test_fetch_refspecs_literals():
    specs = H.fetch_refspecs([DEFAULT_PROJECT, PROJECT])
    assert "+refs/heads/main:refs/remotes/origin/main" in specs
    assert "+refs/heads/claim/*:refs/remotes/origin/claim/*" in specs
    assert f"+refs/heads/claim/{PROJECT}/*:refs/remotes/origin/claim/{PROJECT}/*" in specs
    # 没有 projects 上下文的老调用方仍走全量，不破坏总控/看板。
    assert H.fetch_refspecs(None) == ["+refs/heads/*:refs/remotes/origin/*"]


# -- 2. 项目闸门：缺省回归 + 跨项目 assign + 跨项目依赖 ---------------------- #

def _fake_worker(h, cfg):
    w = object.__new__(H.Worker)
    w.name = "a1"
    w.h = h
    w.cfg = cfg
    return w


def test_agent_without_projects_still_sees_all_default_cards(world):
    world.hive("task", "new", "--id", DEFAULT_CARD, "--title", "默认卡",
               "--repo", "light", "--body", "x")
    default_card = world.card(DEFAULT_CARD)
    assert H.agent_projects({}) == [DEFAULT_PROJECT]
    assert H.project_gate(default_card, {})[0] is True

    # 老 agent：连 projects 字段都没有，仍可领默认组卡。
    w = _fake_worker(H.Hive(world.hive1), {})
    assert w._project_skip(DEFAULT_CARD, default_card) is False
    assert w.preflight_pending([(DEFAULT_CARD, default_card)]) == [(DEFAULT_CARD, default_card)]


def test_cross_project_card_is_skipped_and_assign_refused(world, capsys):
    world.hive("task", "new", "--id", DEFAULT_CARD, "--title", "默认卡",
               "--repo", "light", "--body", "x")
    default_card = world.card(DEFAULT_CARD)
    cfg = {"projects": [PROJECT]}
    w = _fake_worker(H.Hive(world.hive1), cfg)

    assert H.project_gate(default_card, cfg) == (
        False, f"该卡属于项目 {DEFAULT_PROJECT}，本机未加入（本机项目：{PROJECT}）")
    assert w._project_skip(DEFAULT_CARD, default_card) is True
    assert w.preflight_pending([(DEFAULT_CARD, default_card)]) == []

    # 人工 assign 的跨项目卡：直接调 claim 也要在 push 之前被拒，并说明原因。
    w.last_claim_error = None
    assert w.claim(DEFAULT_CARD) is False
    err = capsys.readouterr().err
    assert f"该卡属于项目 {DEFAULT_PROJECT}，本机未加入" in err
    assert w.last_claim_error is not None
    assert w.last_claim_error.kind == "project"


def test_cross_project_dependency_warns_instead_of_looking_satisfied(capsys):
    h = SimpleNamespace(_project_for=lambda tid: DEFAULT_PROJECT,
                        result_info=lambda tid: None)
    w = _fake_worker(h, {"projects": [PROJECT]})
    card = {"id": PROJECT_CARD, "state": "ready", "project": PROJECT,
            "depends_on": [DEFAULT_CARD]}
    missing = w._dep_gate(PROJECT_CARD, card)
    assert missing == [DEFAULT_CARD]
    err = capsys.readouterr().err
    assert "依赖卡不可见" in err
    assert "需总控确认" in err
    assert "不会静默当作无依赖" in err
    # 同一依赖只提示一次，常驻 worker 不会每 30s 刷屏（缺依赖日志仍会有）。
    w._dep_gate(PROJECT_CARD, card)
    assert "依赖卡不可见" not in capsys.readouterr().err


def test_empty_project_fetch_warns_when_main_has_cards(tmp_path, capsys):
    """main 上有项目卡但 origin/claim/<p>/ 一条都没有 ⇒ 不能当 0 任务。"""
    bare = tmp_path / "only-main.git"
    _git(["init", "--bare", "-b", "main", bare])
    seed = tmp_path / "only-main-seed"
    seed.mkdir()
    _git(["init", "-b", "main", seed])
    d = seed / "tasks" / PROJECT
    d.mkdir(parents=True)
    (d / f"{PROJECT_CARD}.md").write_text(
        f"---\nid: {PROJECT_CARD}\nstate: ready\nproject: {PROJECT}\n---\n",
        encoding="utf-8")
    identity = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    _git(["add", "-A"], seed, env=identity)
    _git(["commit", "-m", "add card"], seed, env=identity)
    _git(["remote", "add", "origin", bare], seed)
    _git(["push", "-u", "origin", "main"], seed)
    worker = tmp_path / "only-main-worker"
    _git(["clone", "-q", bare, worker])

    h = H.Hive(worker)
    h.set_fetch_scope([PROJECT])
    assert h.warn_empty_project_fetch()
    assert "fetch 过滤配置有误" in capsys.readouterr().err
    assert h.warn_empty_project_fetch() == []  # 只提示一次


# -- 3. CLI / 集群可见性 ----------------------------------------------------- #

def test_agent_add_projects_and_show(world):
    world.hive("task", "new", "--id", DEFAULT_CARD, "--title", "默认卡",
               "--repo", "light", "--body", "x")
    world.hive("task", "new", "--id", PROJECT_CARD, "--title", "项目卡",
               "--repo", "light", "--project", PROJECT, "--body", "x")
    world.hive("agent", "add", "--name", "a1", "--mode", "manual",
               "--projects", f"light,{PROJECT}",
               "--repo", f"light={world.code_clone('a1')}")
    cfg = json.loads((world.hive1 / "agents" / "a1.json").read_text(encoding="utf-8"))
    assert cfg["projects"] == ["light", PROJECT]

    out = world.hive("agent", "show", "--name", "a1").stdout
    assert "projects" in out and PROJECT in out
    assert "默认卡" not in out or "项目可见卡" in out
    payload = world.hive_json("agent", "show", "--name", "a1")
    assert payload["projects"] == ["light", PROJECT]
    assert payload["project_cards"][PROJECT] == 1
    assert payload["project_cards"]["light"] == 0
    assert "last_scoped_fetch" in payload


def test_agent_add_defaults_to_default_project(world):
    world.hive("agent", "add", "--name", "a0", "--mode", "manual",
               "--repo", f"light={world.code_clone('a0')}")
    cfg = json.loads((world.hive1 / "agents" / "a0.json").read_text(encoding="utf-8"))
    assert cfg["projects"] == [DEFAULT_PROJECT]


def test_cluster_heartbeat_reports_projects(tmp_path):
    import hive_cluster as HC

    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "a1.json").write_text(json.dumps({
        "name": "a1", "capabilities": ["gpu"], "projects": [DEFAULT_PROJECT, PROJECT],
    }), encoding="utf-8")
    (agents / "a2.json").write_text(json.dumps({
        "name": "a2", "capabilities": [],
    }), encoding="utf-8")  # 老 agent：默认只有 default

    stub = SimpleNamespace(config=SimpleNamespace(hive_dir=tmp_path))
    stub._agent_projects = HC.Cluster._agent_projects
    rows = {r["name"]: r for r in HC.Cluster._local_agents(stub)}
    assert rows["a1"]["projects"] == [DEFAULT_PROJECT, PROJECT]
    assert rows["a2"]["projects"] == [DEFAULT_PROJECT]

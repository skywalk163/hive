"""T-0800：cluster serve 纯本地同步模式。

验收口径：
  * `HIVE_CLUSTER_SYNC_LOCAL_ONLY=1` 时事件驱动的同步与本地对账**零网络 git**
    （没有 ls-remote / fetch），只用本地 `refs/remotes/origin/*` 做判定与 ff；
  * 三态判定（干净可 ff / 分叉 / 脏）在这条路径上不变；
  * T2 定时兜底那一次对账**仍然走网络**（可配，设 0 则永不联网）；
  * 纯本地模式下的跨仓全局限速不再被 8 仓交替绕过，被挡下的仓进 pending
    下一拍补上，事件不丢。
"""
from __future__ import annotations

import pytest

import hive
import hive_cluster as hc
from conftest import sh


def _head(path) -> str:
    return sh(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout.strip()


def _advance_origin(world, repo):
    """在另一个克隆里推一个新提交到 origin，并让 repo 的本地 origin/main 也知道。

    第二步用 `git fetch` 是**测试搭台**：模拟「上次联网同步过、本地已有
    origin/main」，被测代码本身不许发网络。
    """
    other = world.code_clone("other")
    (other / "local-only.txt").write_text("from origin\n", encoding="utf-8")
    sh(["git", "add", "-A"], cwd=other, env=world.git_env)
    sh(["git", "commit", "-q", "-m", "origin move"], cwd=other, env=world.git_env)
    sh(["git", "push", "-q", "origin", "main"], cwd=other, env=world.git_env)
    target = _head(other)
    sh(["git", "fetch", "-q", "origin"], cwd=repo, env=world.git_env)
    assert target != _head(repo)
    return target


@pytest.fixture()
def git_calls(monkeypatch):
    """记录 RepoSyncAgent 走的所有 git 调用（含 ls-remote / fetch）。"""
    seen: list[list[str]] = []
    real = hc._git_capture

    def spy(cmd, *a, **kw):
        seen.append(list(cmd))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(hc, "_git_capture", spy)
    return seen


def _network_forbidden(monkeypatch):
    """hive 侧的网络出口全部改成「一碰就炸」。"""
    def boom(*a, **kw):
        raise AssertionError(f"纯本地模式不该发网络 git：{a[:2]}")

    monkeypatch.setattr(hive, "git_net", boom)
    monkeypatch.setattr(hive, "fetch_if_changed", boom)
    monkeypatch.setattr(hive, "remote_head", boom)


def _net_calls(seen):
    out = []
    for cmd in seen:
        if "ls-remote" in cmd:
            out.append(cmd)
        elif "fetch" in cmd and "git" in cmd[0:1]:
            out.append(cmd)
    return out


def _agent(world, tmp_path, *, t2=None, global_min=None, local_only=True):
    cfg = hc.Config(state_dir=tmp_path / "sync-state", hive_dir=world.hive1,
                    discover=False, port=0, sync_local_only=local_only)

    class FakeCluster:
        config = cfg

        @staticmethod
        def snapshot():
            return {"events": []}

    agent = hc.RepoSyncAgent(FakeCluster())
    if t2 is not None:
        agent.t2_remote_interval_s = t2
    if global_min is not None:
        agent.event_global_min_interval_s = global_min
    return agent


def test_local_only_event_sync_has_no_network_git(world, tmp_path, monkeypatch,
                                                  git_calls):
    """事件驱动的同步：只读本地 origin/main 完成 ff，零 ls-remote / fetch。"""
    world.add_agent("fb", mode="manual")
    repo = world.code_clone("fb")
    target = _advance_origin(world, repo)

    agent = _agent(world, tmp_path)
    assert agent.local_only is True
    _network_forbidden(monkeypatch)

    agent._sync_repo("light", target)

    assert _head(repo) == target, "纯本地模式下应能用本地 origin/main 快进"
    assert agent.status()["repos"]["light"]["status"] in (
        "fast-forwarded", "up-to-date")
    assert _net_calls(git_calls) == [], _net_calls(git_calls)


def test_local_only_reconcile_reads_local_ref(world, tmp_path, monkeypatch,
                                              git_calls):
    """T2 被关掉（=0）时，对账只读本地 refs/remotes/origin/main。"""
    world.add_agent("fb", mode="manual")
    repo = world.code_clone("fb")
    target = _advance_origin(world, repo)

    agent = _agent(world, tmp_path, t2=0)
    _network_forbidden(monkeypatch)

    agent._reconcile()

    assert _head(repo) == target
    assert agent.status()["repos"]["light"]["status"] in (
        "fast-forwarded", "up-to-date")
    assert _net_calls(git_calls) == [], _net_calls(git_calls)


def test_t2_fallback_still_uses_network(world, tmp_path, monkeypatch, git_calls):
    """T2 兜底那一次对账必须真的去远端问一遍（可配，不是被悄悄关掉）。"""
    world.add_agent("fb", mode="manual")
    repo = world.code_clone("fb")
    _advance_origin(world, repo)

    agent = _agent(world, tmp_path, t2=300)
    # 模拟「距上次联网兜底已经超过 T2 周期」
    agent._last_remote_reconcile = 0.0

    seen_net = []
    real = hc._git_capture

    def spy(cmd, *a, **kw):
        if "ls-remote" in cmd or "fetch" in cmd:
            seen_net.append(list(cmd))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(hc, "_git_capture", spy)
    agent._reconcile()

    assert any("ls-remote" in c for c in seen_net), seen_net
    assert agent.status()["last_remote_reconcile"]


def test_local_only_diverged_state_unchanged(world, tmp_path, monkeypatch,
                                             git_calls):
    """三态不变：本地与 origin/main 分叉 → diverged，零写（HEAD 不动）。"""
    world.add_agent("fb", mode="manual")
    repo = world.code_clone("fb")
    _advance_origin(world, repo)
    (repo / "mine.txt").write_text("local only\n", encoding="utf-8")
    sh(["git", "add", "-A"], cwd=repo, env=world.git_env)
    sh(["git", "commit", "-q", "-m", "local commit"], cwd=repo, env=world.git_env)
    head_before = _head(repo)

    agent = _agent(world, tmp_path, t2=0)
    _network_forbidden(monkeypatch)

    agent._sync_repo("light", "")

    assert _head(repo) == head_before, "分叉时不许自动合并 / 重置"
    rec = agent.status()["repos"]["light"]
    assert rec["status"] == "diverged", rec
    assert _net_calls(git_calls) == []


def test_local_only_global_gate_spreads_repos(world, tmp_path, monkeypatch):
    """8 仓交替不再绕过防抖：一轮只放一个仓，其余进 pending 下一拍补。"""
    calls: list[str] = []
    agent = _agent(world, tmp_path, t2=0, global_min=30)

    class FakeHive:
        @staticmethod
        def _sync_one_repo(name, path, **kw):
            calls.append(name)
            assert kw.get("allow_remote") is False, "纯本地模式不许带网络"
            return {"status": "up-to-date"}

    monkeypatch.setattr(agent, "_repos", lambda: {
        "light": tmp_path / "light", "hive": tmp_path / "hive"})
    monkeypatch.setattr(agent, "_hive_obj", lambda: FakeHive())
    monkeypatch.setattr(agent, "_git_rev", lambda path, ref: "a" * 12)
    agent.event_min_interval_s = 180

    class FakeCluster:
        config = agent.config
        events = []

        @classmethod
        def snapshot(cls):
            return {"events": list(cls.events)}

    agent.cluster = FakeCluster()
    FakeCluster.events.append({
        "id": "1", "type": "repo.updated",
        "data": {"repos": [{"name": "light", "sha": "b" * 12},
                           {"name": "hive", "sha": "b" * 12}]},
    })

    agent._consume_events()
    assert calls == ["light"], calls
    assert agent.status()["pending"] == ["hive"]

    # 时间往前走，pending 的仓下一拍补上，事件没丢
    agent._last_sync_at -= 60
    agent._drain_pending()
    assert calls == ["light", "hive"], calls
    assert agent.status()["pending"] == []


def test_local_only_off_by_default(world, tmp_path, monkeypatch):
    """不设 env / 不传参数时行为与改动前一致（照常允许远端）。"""
    monkeypatch.delenv(hc.SYNC_LOCAL_ONLY_ENV, raising=False)
    cfg = hc.Config(state_dir=tmp_path / "sync-state", hive_dir=world.hive1,
                    discover=False, port=0)
    assert cfg.sync_local_only is False

    class FakeCluster:
        config = cfg

        @staticmethod
        def snapshot():
            return {"events": []}

    agent = hc.RepoSyncAgent(FakeCluster())
    assert agent.local_only is False
    assert agent.t2_remote_interval_s == 0.0
    assert agent.event_global_min_interval_s == 0.0  # 老部署不加限速
    assert agent._t2_remote_due() is True
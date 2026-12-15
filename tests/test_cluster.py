"""hive 集群层测试：发现/注册/选主/任期围栏/化身号/租约宽限/HTTP 接口。

这些测试全部用 127.0.0.1 + 临时端口，关闭 UDP 广播（避免和开发机上的真集群
抢 8789），只保留可重复的 HTTP 路径。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import hive
import hive_cluster as hc
from conftest import HIVE, sh, ROOT


def wait_until(fn, timeout: float = 6.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception:  # noqa: BLE001  测试轮询期间状态可能正好在变
            pass
        time.sleep(interval)
    return last


@pytest.fixture()
def cluster_factory(tmp_path):
    clusters: list[hc.Cluster] = []

    def make(name: str, seeds=None, **kw):
        cfg = hc.Config(
            state_dir=kw.pop("state_dir", tmp_path / name),
            name=name,
            host=kw.pop("host", "127.0.0.1"),
            port=kw.pop("port", 0),
            advertise=kw.pop("advertise", "127.0.0.1"),
            discover=kw.pop("discover", False),
            seeds=seeds or [],
            hive_dir=kw.pop("hive_dir", tmp_path / "repo"),
            heartbeat_interval=kw.pop("heartbeat_interval", 0.08),
            peer_timeout=kw.pop("peer_timeout", 0.5),
            dead_timeout=kw.pop("dead_timeout", 1.2),
            election_min=kw.pop("election_min", 0.3),
            election_jitter=kw.pop("election_jitter", 0.1),
            leader_lease=kw.pop("leader_lease", 0.7),
            lease_grace=kw.pop("lease_grace", 2.0),
            # 票池 TTL 在测试里缩短：既验证「成员>1 时不能自封」，又能在
            # 几秒内看到成员自然过期、单节点重新当选，不把用例拖到分钟级。
            membership_ttl=kw.pop("membership_ttl", 2.0),
            **kw,
        )
        c = hc.Cluster(cfg)
        c.start()
        clusters.append(c)
        return c

    yield make
    for c in clusters:
        try:
            c.stop()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 身份 / 快照
# --------------------------------------------------------------------------- #

def test_identity_persists_and_incarnation_increases(tmp_path):
    one = hc.Identity(tmp_path, "fb88")
    two = hc.Identity(tmp_path, "fb88")
    assert one.node_id == two.node_id
    assert two.incarnation > one.incarnation
    other = hc.Identity(tmp_path, "win10")
    assert other.node_id != one.node_id


def test_single_node_becomes_leader(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader"), "单节点应自动当选"
    snap = a.snapshot()
    assert snap["leader"]["id"] == a.node_id
    assert snap["term"] >= 1
    assert snap["alive"] == 1 and snap["known"] == 1
    assert snap["quorum"] == 1
    assert any(e["type"] == "leader_elected" for e in snap["events"])


# --------------------------------------------------------------------------- #
# 注册 / 双向信息
# --------------------------------------------------------------------------- #

def test_two_nodes_register_and_share_state(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id), "B 应注册到 A"
    assert wait_until(lambda: len([n for n in a.snapshot()["nodes"]
                                   if n["status"] == "alive"]) == 2)
    assert b.term == a.term
    assert any(n["id"] == b.node_id for n in a.snapshot()["nodes"])

    b.publish_progress({"task": "T-0001", "agent": "b", "state": "running",
                        "progress": 33, "step": "写测试"})
    assert wait_until(lambda: (a.progress.get("T-0001") or {}).get("progress") == 33)
    assert wait_until(lambda: any(e["type"] == "task_progress"
                                  for e in a.snapshot()["events"]))


def test_progress_and_lease_forwarding(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)

    b.publish_lease({"task": "T-0002", "agent": "b",
                     "lease_until": hc._iso(time.time() + 60),
                     "lease_until_epoch": time.time() + 60})
    assert wait_until(lambda: "T-0002" in a.leases)
    assert a.leases["T-0002"]["agent"] == "b"

    b.release_lease("T-0002")
    assert wait_until(lambda: a.leases.get("T-0002", {}).get("released") is True)


# --------------------------------------------------------------------------- #
# 选主 / 故障恢复
# --------------------------------------------------------------------------- #

def test_failover_after_graceful_leader_stop(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)
    old_term = b.term

    a.stop()
    assert wait_until(lambda: b.role == "leader", timeout=6), "A 退出后 B 应接任"
    assert b.term > old_term
    assert b.leader_id == b.node_id
    assert wait_until(lambda: any(e["type"] == "leader_elected"
                                  for e in b.snapshot()["events"]))


def test_failover_after_leader_crash(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)

    # 模拟崩溃：不走 resign，只停循环和 HTTP。B 只能靠租约超时发现。
    a._stop.set()
    a._http.shutdown()
    a._http.server_close()
    hc.drop_http_pool_for(a.url)  # 丢掉同伴手里到"已崩溃"主控的 Keep-Alive

    assert wait_until(lambda: b.role == "leader", timeout=8), "崩溃的 A 应被租约超时判死"
    assert b.leader_id == b.node_id


def test_lease_grace_after_failover(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)
    b.publish_lease({"task": "T-0003", "agent": "b",
                     "lease_until": hc._iso(time.time() + 60),
                     "lease_until_epoch": time.time() + 60})
    assert wait_until(lambda: "T-0003" in a.leases)

    a.stop()
    assert wait_until(lambda: b.role == "leader", timeout=6)
    lease = wait_until(lambda: b.leases.get("T-0003"))
    assert lease, "新主应恢复已知租约"
    assert float(lease.get("grace_until_epoch") or 0) > time.time(), \
        "新主上任应给在飞租约恢复宽限期"


# --------------------------------------------------------------------------- #
# 任期围栏 / 化身号
# --------------------------------------------------------------------------- #

def test_vote_fencing_and_single_vote_per_term(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    term = a.term

    code, resp = a.handle_vote({"term": term - 1, "candidate": {
        "id": "old-node", "incarnation": 1}})
    assert code == 200 and resp["granted"] is False
    assert resp["reason"] == "stale_term"

    code, resp = a.handle_vote({"term": term + 1, "candidate": {
        "id": "cand-1", "incarnation": time.time_ns()}})
    assert code == 200 and resp["granted"] is True
    code, resp = a.handle_vote({"term": term + 1, "candidate": {
        "id": "cand-2", "incarnation": time.time_ns()}})
    assert code == 200 and resp["granted"] is False


def test_stale_incarnation_rejected(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    node = {"id": "peer-1", "name": "peer", "host": "127.0.0.1",
            "port": 1234, "url": "http://127.0.0.1:1234",
            "incarnation": 1000}
    a.handle_register({"node": node})
    stale = dict(node, name="old-peer", incarnation=999)
    a.handle_register({"node": stale})
    rec = a.snapshot()
    peer = next(n for n in rec["nodes"] if n["id"] == "peer-1")
    assert peer["name"] == "peer", "低化身号不应覆盖已知记录"

    newer = dict(node, name="new-peer", incarnation=1001)
    a.handle_register({"node": newer})
    rec = a.snapshot()
    peer = next(n for n in rec["nodes"] if n["id"] == "peer-1")
    assert peer["name"] == "new-peer"


def test_stale_term_write_rejected(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    a.term = 9
    code, resp = a.handle_push({"task": "T-0004", "term": 8,
                                "agent": "zombie", "progress": 10})
    assert code == 409 and resp.get("stale") is True
    code, resp = a.handle_lease({"task": "T-0004", "term": 8,
                                 "agent": "zombie"})
    assert code == 409 and resp.get("stale") is True


# --------------------------------------------------------------------------- #
# HTTP / token / 长轮询
# --------------------------------------------------------------------------- #

def test_http_token_required_for_state(cluster_factory):
    a = cluster_factory("a", token="s3cret")
    assert wait_until(lambda: a.role == "leader")
    code, health = hc.http_json(f"{a.url}/api/cluster/health")
    assert code == 200 and health["ok"] is True
    code, _ = hc.http_json(f"{a.url}/api/cluster/state")
    assert code == 401
    code, body = hc.http_json(f"{a.url}/api/cluster/state", token="s3cret")
    assert code == 200 and body["state"]["leader"]["id"] == a.node_id
    code, _ = hc.http_json(f"{a.url}/api/cluster/register", "POST",
                           {"node": {"id": "x", "incarnation": 1}})
    assert code == 401


def test_long_poll_returns_on_new_generation(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    since = a.snapshot()["generation"]
    result = {}

    def poll():
        result["state"] = a.handle_wait({"since": [str(since)], "timeout": ["5"]})

    import threading
    t = threading.Thread(target=poll, daemon=True)
    t.start()
    time.sleep(0.15)
    a.publish_progress({"task": "T-0005", "agent": "a", "progress": 50})
    t.join(timeout=4)
    assert result["state"]["generation"] > since
    assert result["state"]["progress"]["T-0005"]["progress"] == 50


def test_discovery_reply_shape(cluster_factory):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    reply = a.discovery_reply()
    assert reply["hive"] == "announce" and reply["proto"] == hc.PROTOCOL
    assert reply["cluster"] == a.config.cluster_id
    assert reply["node"]["id"] == a.node_id
    assert reply["leader"]["id"] == a.node_id
    assert reply["port"] == a.port


# --------------------------------------------------------------------------- #
# CLI / 离线状态
# --------------------------------------------------------------------------- #

def test_cli_status_offline_reads_snapshot(tmp_path):
    cfg = hc.Config(state_dir=tmp_path, name="offline", host="127.0.0.1",
                    port=0, advertise="127.0.0.1", discover=False)
    c = hc.Cluster(cfg)
    c.start()
    assert wait_until(lambda: c.role == "leader")
    c.stop()
    env = {**os_environ(), "HIVE_TESTING": "1", "HIVE_CLUSTER_STATE": str(tmp_path)}
    p = sh([sys.executable, HIVE, "--dir", str(ROOT), "cluster", "status",
            "--state-dir", str(tmp_path), "--json"], env=env, check=False)
    assert p.returncode == 0, p.stderr
    data = json.loads(p.stdout)
    assert data["running"] is False
    assert data["state"]["self"]["name"] == "offline"
    assert data["state"]["term"] >= 1


def test_hive_parser_exposes_cluster():
    parser = hive.build_parser()
    args = parser.parse_args(["--dir", ".", "cluster", "status"])
    assert args.func is hive.cmd_cluster
    assert args.action == "status"


def os_environ():
    import os
    return dict(os.environ)


# --------------------------------------------------------------------------- #
# hive.py 的本地发布通道（worker 实际走的那条）
# --------------------------------------------------------------------------- #

def test_hive_py_publishes_progress_and_lease(cluster_factory, monkeypatch):
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    monkeypatch.setenv("HIVE_CLUSTER_PORT", str(a.port))
    monkeypatch.setenv("HIVE_CLUSTER_STATE", str(a.config.state_dir))
    monkeypatch.setenv("HIVE_CLUSTER_ALLOW_TEST", "1")

    assert hive.cluster_publish_progress({
        "task": "T-0100", "agent": "fb", "state": "running",
        "progress": 61, "step": "写代码", "updated_at": hc._iso()})
    assert hive.cluster_publish_lease({
        "task": "T-0100", "agent": "fb",
        "lease_until": hc._iso(time.time() + 300),
        "lease_until_epoch": time.time() + 300})
    assert wait_until(lambda: (a.progress.get("T-0100") or {}).get("progress") == 61)
    assert wait_until(lambda: a.leases.get("T-0100"))

    assert hive.cluster_release_lease("T-0100")
    assert wait_until(lambda: a.leases["T-0100"].get("released") is True)


def test_init_copies_cluster_module(world):
    """协调仓 init 时把集群模块一起带上，否则每台机器都得手拷。"""
    assert (world.hive1 / "hive_cluster.py").exists()


def test_three_node_crash_elects_exactly_one_leader(cluster_factory):
    """3 节点主节点崩溃：剩下两台必须只选出一个主节点，不能各自以「1 节点多数」当选。

    这依赖跟随者之间的 gossip 心跳：主节点死后，B/C 仍能互相看到对方 alive，
    多数门槛才是 2 而不是 1。
    """
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    c = cluster_factory("c", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id and c.leader_id == a.node_id)
    assert wait_until(lambda: len([n for n in a.snapshot()["nodes"]
                                   if n["status"] == "alive"]) == 3)

    # 模拟 A 崩溃（不 resign）
    a._stop.set()
    a._http.shutdown()
    a._http.server_close()
    hc.drop_http_pool_for(a.url)  # 丢掉同伴手里到"已崩溃"主控的 Keep-Alive

    assert wait_until(lambda: b.role == "leader" or c.role == "leader", timeout=8)
    # 给可能已经启动的第二轮选举一个窗口；最终必须只有一个 leader。
    time.sleep(1.5)
    leaders = [n for n in (b, c) if n.role == "leader"]
    assert len(leaders) == 1, f"出现双主：{[(n.config.name, n.term) for n in (b, c)]}"
    winner = leaders[0]
    loser = c if winner is b else b
    assert wait_until(lambda: loser.leader_id == winner.node_id, timeout=4)


def test_udp_discovery_roundtrip(tmp_path):
    """UDP 发现真实往返：一个节点起 listener，另一个 Discovery 发 discover 收 announce。

    不依赖两台机器/两个 listener 绑同一端口，避免 CI 上的 UDP 行为差异。
    """
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    udp_port = probe.getsockname()[1]
    probe.close()

    cfg = hc.Config(state_dir=tmp_path / "udp-node", name="udp-node",
                    host="127.0.0.1", port=0, advertise="127.0.0.1",
                    discover=True, discovery_port=udp_port, seeds=[],
                    heartbeat_interval=0.1, peer_timeout=0.6,
                    election_min=0.3, leader_lease=0.7)
    c = hc.Cluster(cfg)
    try:
        c.start()
        wait_until(lambda: c.role == "leader", timeout=4)
        # 用一个独立身份的 Discovery 发包；c 的 listener 会忽略自己的 node_id。
        sender_cfg = hc.Config(state_dir=tmp_path / "udp-sender", name="udp-sender",
                               host="127.0.0.1", port=0, advertise="127.0.0.1",
                               discover=True, discovery_port=udp_port, seeds=[])
        sender = hc.Cluster(sender_cfg)
        d = hc.Discovery(sender)
        replies = d.discover(timeout=1.5)
        assert any((r.get("node") or {}).get("id") == c.node_id for r in replies), \
            f"没有收到本节点的 announce：{replies}"
        reply = next(r for r in replies if (r.get("node") or {}).get("id") == c.node_id)
        assert reply["leader"]["id"] == c.node_id
        assert reply["port"] == c.port
    finally:
        c.stop()


def test_observer_does_not_elect(cluster_factory):
    """P0：verify-only 机器设 electable=false，只观察、不参选。"""
    a = cluster_factory("a")
    b = cluster_factory("b", seeds=[a.url], electable=False)
    assert wait_until(lambda: a.snapshot().get("role") == "leader", timeout=6)
    assert wait_until(lambda: b.snapshot().get("role") != "leader", timeout=1)

    sb = b.snapshot()
    assert sb["self"]["electable"] is False
    assert sb["role"] != "leader"

    def _sees_b():
        nodes = {n.get("name"): n for n in a.snapshot().get("nodes") or []}
        return nodes.get("b")

    nb = wait_until(_sees_b, timeout=4)
    assert nb is not None and nb.get("electable") is False


def test_store_claim_replicates_and_failover(cluster_factory):
    """P2a：leader CAS + 复制到 follower；leader 挂后新主仍看得到 claim。"""
    a = cluster_factory("a", store_enabled=True)
    b = cluster_factory("b", seeds=[a.url], store_enabled=True)
    c = cluster_factory("c", seeds=[a.url], store_enabled=True)
    for node in (a, b, c):
        node.store.ingest_cards({"T-0001": {"id": "T-0001", "state": "ready",
                                           "owner": "", "title": "t",
                                           "lease_minutes": 10}})
    assert wait_until(lambda: a.snapshot().get("role") == "leader", timeout=6)
    assert wait_until(lambda: a.snapshot().get("alive") == 3, timeout=6)

    code, resp = hc.http_json(a.url.rstrip("/") + "/api/cluster/store/claim",
                              "POST", {"task": "T-0001", "agent": "A",
                                       "lease_minutes": 10, "term": a.term},
                              timeout=4.0)
    assert code == 200 and resp.get("ok"), resp
    lease = resp["claim"]["lease_id"]

    def _both_see():
        for n in (b, c):
            claim = n.store.claim_info("T-0001")
            if not claim or claim.get("owner") != "A":
                return False
        return True

    assert wait_until(_both_see, timeout=6)
    assert b.store.claim_info("T-0001")["lease_id"] == lease

    # 第二名抢同一张卡：leader 立即拒绝，不复制
    code, resp = hc.http_json(a.url.rstrip("/") + "/api/cluster/store/claim",
                              "POST", {"task": "T-0001", "agent": "B",
                                       "lease_minutes": 10, "term": a.term},
                              timeout=4.0)
    assert code == 409 and not resp.get("ok"), resp

    # 主节点挂掉，剩两台选新主；已复制的 claim 仍在
    a.stop()
    assert wait_until(lambda: b.snapshot().get("role") == "leader"
                      or c.snapshot().get("role") == "leader", timeout=8)
    leader = b if b.snapshot().get("role") == "leader" else c
    assert leader.store.claim_info("T-0001")["owner"] == "A"


def test_store_election_restriction(cluster_factory):
    """P2a：严格模式下，候选人 store seq 落后时拒票（store_behind）。

    T-0295 的契约：默认 `strict_store_freshness=False` —— store 只是缓存、
    git 才是事实账，落后候选照拿赞成票并留 `vote_store_lag` 痕迹；只有管理员
    显式打开严格模式，商店落后才被当作拒票理由。本用例钉的是「严格模式」这一半
    （默认放行那一半见 tests/test_vote_store_behind.py）。
    """
    c = cluster_factory("a", store_enabled=True, strict_store_freshness=True)
    c.store.ingest_cards({"T-0001": {"id": "T-0001", "state": "ready"}})
    c.store.claim("T-0001", "A", term=c.term, lease_minutes=10)
    assert c.store.last_seq() >= 1

    code, resp = c.handle_vote({
        "term": c.term + 1,
        "candidate": {"id": "behind", "electable": True,
                      "incarnation": 1, "last_store_seq": 0},
    })
    assert code == 200
    assert resp.get("granted") is False
    assert resp.get("reason") == "store_behind", resp
    assert resp.get("strict") is True


def test_worker_claim_store_backend(world, cluster_factory, monkeypatch, tmp_path):
    """claim_backend=store：Worker.claim 走 leader CAS，不再 push Git claim 分支。"""
    world.add_agent("fb", mode="manual")
    world.add_task("T-0001", repo="light")
    c = cluster_factory("a", hive_dir=world.hive1, store_enabled=True,
                        sync_enabled=False)
    assert wait_until(lambda: c.snapshot().get("role") == "leader", timeout=6)
    c.store.ingest_cards(hive.Hive(str(world.hive1)).cards())

    monkeypatch.setenv("HIVE_CLAIM_BACKEND", "store")
    monkeypatch.setenv("HIVE_STORE_PATH", str(c.config.store_path))
    monkeypatch.setenv("HIVE_CLUSTER_PORT", str(c.port))
    monkeypatch.setenv("HIVE_CLUSTER_STATE", str(c.config.state_dir))
    monkeypatch.setenv("HIVE_CLUSTER_ALLOW_TEST", "1")

    w = hive.Worker(str(world.hive1), "fb",
                    hive_state=str(tmp_path / "worker-state"))
    assert w.claim("T-0001") is True
    claim = c.store.claim_info("T-0001")
    assert claim and claim["owner"] == "fb", claim
    assert world.refs("refs/heads/claim/T-0001") == []


def test_store_dispatch_assigns_without_git(world, cluster_factory,
                                             monkeypatch, tmp_path):
    """P2b：store 模式下 dispatch 直接 store assign，Worker.pending 不依赖 Git inbox。"""
    world.add_agent("fb", "exec", caps=["freebsd"], command="true",
                    repos={"hive": world.code_clone("fb")})
    world.add_task("T-0001", repo="hive")
    c = cluster_factory("a", hive_dir=world.hive1, store_enabled=True,
                        sync_enabled=False)
    assert wait_until(lambda: c.snapshot().get("role") == "leader", timeout=6)
    c.store.ingest_cards(hive.Hive(str(world.hive1)).cards())

    monkeypatch.setenv("HIVE_CLAIM_BACKEND", "store")
    monkeypatch.setenv("HIVE_STORE_PATH", str(c.config.store_path))
    monkeypatch.setenv("HIVE_CLUSTER_PORT", str(c.port))
    monkeypatch.setenv("HIVE_CLUSTER_STATE", str(c.config.state_dir))
    monkeypatch.setenv("HIVE_CLUSTER_ALLOW_TEST", "1")

    h = hive.Hive(str(world.hive1))
    h.cmd_dispatch(apply=True, only_agent="fb")
    row = c.store.task("T-0001")
    assert row["state"] == "assigned" and row["owner"] == "fb", row
    # Git 卡面没有 assign（store 模式不再写 owner/state）
    assert world.card("T-0001")["state"] == "ready"
    assert world.card("T-0001")["owner"] in (None, "")

    w = hive.Worker(str(world.hive1), "fb",
                    hive_state=str(tmp_path / "worker-state"))
    assert any(tid == "T-0001" for tid, _ in w.pending())
    assert w.claim("T-0001") is True
    assert c.store.claim_info("T-0001")["owner"] == "fb"


def test_store_commit_failure_does_not_apply_locally(cluster_factory, monkeypatch):
    """prepare 成功但 commit 未达多数：leader 本地也不能先应用。"""
    c = cluster_factory("a", store_enabled=True)
    assert wait_until(lambda: c.snapshot().get("role") == "leader", timeout=6)
    c.store.ingest_cards({"T-0001": {"id": "T-0001", "state": "ready",
                                    "title": "t"}})
    monkeypatch.setattr(c, "_replicate_op", lambda op: True)
    monkeypatch.setattr(c, "_commit_op_replicated", lambda seq: False)
    code, resp = c.handle_store("claim", {"task": "T-0001", "agent": "A",
                                          "lease_minutes": 10, "term": c.term})
    assert code == 503 and resp.get("code") == "E_NO_QUORUM_COMMIT", resp
    assert c.store.claim_info("T-0001") is None
    assert c.store.commit_seq() == 0
    assert c.store.last_seq() == 1


# --------------------------------------------------------------------------- #
# 人工切主控：promote / prefer（「谁当主控」由人说了算）
# --------------------------------------------------------------------------- #

def test_promote_moves_leadership(cluster_factory):
    """人工把从属节点推上主控：它当选、原主控降级、任期推进。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)
    old_term = a.term

    code, body = b.handle_promote({"force": True})
    assert code == 200 and body["ok"], body
    assert b.role == "leader"
    assert body["previous_leader"] == a.node_id
    assert wait_until(lambda: a.role == "follower"), "原主控必须降级，不能留下双主"
    assert wait_until(lambda: a.leader_id == b.node_id)
    assert b.term > old_term
    assert any(e["type"] == "leader_elected" for e in b.snapshot()["events"])


def test_promote_leader_is_noop(cluster_factory):
    """已经是主控时 promote 幂等，不该白涨一期任期。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    term = a.term
    code, body = a.handle_promote({})
    assert code == 200 and body.get("already") is True
    assert a.term == term


def test_promote_observer_rejected(cluster_factory):
    """observer（electable=false）不能被推上主控。"""
    a = cluster_factory("a", electable=False)
    code, body = a.handle_promote({})
    assert code == 409 and not body["ok"]
    assert "observer" in body["error"]


def test_preferred_leader_gets_zero_delay(cluster_factory):
    """首选主控节点的选举延迟为 0：主控一失联它立刻发起选举。"""
    a = cluster_factory("a", preferred_leader="a")
    assert wait_until(lambda: a.role == "leader")
    with a.lock:
        assert a._election_delay_locked() == 0.0
        assert a._preferred_leader_id_locked() == a.node_id


def test_non_preferred_node_yields_a_window(cluster_factory):
    """非首选节点要让出一个选举窗口，避免和首选节点同轮打平。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], preferred_leader="a")
    assert wait_until(lambda: b.leader_id == a.node_id)
    assert wait_until(lambda: b._preferred_leader_id_locked() == a.node_id)
    with b.lock:
        delay = b._election_delay_locked()
    # 默认延迟是 election_min + rank*jitter；非首选至少再加一个 election_min
    assert delay >= b.config.election_min * 1.9, delay


def test_preferred_offline_falls_back(cluster_factory):
    """首选节点不在线 / 不存在时，本机立刻可竞选 —— 不能拖慢整个集群。

    T-0328 之后更快：首选不在时本机就是最强候选，delay=0 直接 CLAIM。
    用户明确要求「单台机器自己就是主」，不该再等 election_min。
    """
    a = cluster_factory("a", preferred_leader="ghost-node")
    assert wait_until(lambda: a.role == "leader")
    with a.lock:
        assert a._election_delay_locked() == 0.0, \
            "首选不在线、又没有更强节点时，本机应当立刻竞选"


def test_single_node_becomes_leader_immediately(cluster_factory):
    """单机必须直接当主（用户原话：单台机器自己就是主啊）。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader", timeout=5)
    with a.lock:
        assert a._election_delay_locked() == 0.0
        assert a._has_stronger_peer_locked() == ""


def test_higher_priority_joins_and_preempts(cluster_factory):
    """T-0589：权重不同就按权重叫主，高权重节点可以抢占低权重在任主。

    现场：fb98(20) 抢不过 Mac(2)。用户原话：「权重大的为主」。
    """
    a = cluster_factory("a", leader_priority=2)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=20)
    assert wait_until(lambda: b.leader_id == a.node_id, timeout=8)
    # b 先认了 a 为主，但权重 20 > 2，应按用户要求发起抢占
    assert wait_until(lambda: b.role == "leader", timeout=10), \
        "高权重节点应能抢占低权重在任主控"
    assert wait_until(lambda: a.leader_id == b.node_id, timeout=8), \
        "原主控应承认高权重新主"


def test_force_vote_overrides_store_behind(cluster_factory):
    """严格模式下人工夺权仍放行落后候选（git 才是事实账），且留审计事件。

    T-0295：`force` 只在与严格闸门共存时才有意义 —— 默认模式本来就放行。
    所以本用例显式打开 `strict_store_freshness=True` 来验证「force 能压过闸门」。
    """
    a = cluster_factory("a", strict_store_freshness=True)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)

    class _FakeStore:
        def commit_seq(self):
            return 99

    cand = b._self_node()
    cand["last_store_seq"] = 1  # 比 A 的 99 落后
    a.store = _FakeStore()
    try:
        term = a.term + 5
        code, body = a.handle_vote({"term": term, "candidate": cand})
        assert body.get("granted") is False
        assert body.get("reason") == "store_behind"

        code, body = a.handle_vote({"term": term, "candidate": cand, "force": True})
        assert body.get("granted") is True, body
        assert any(e["type"] == "leader_forced" for e in a.snapshot()["events"]), \
            "强制放行必须留审计痕迹"
    finally:
        a.store = None


def test_force_vote_can_be_disabled(cluster_factory):
    """HIVE_CLUSTER_ALLOW_FORCE_PROMOTE=0 时，严格闸门下 force 也压不过去。

    给「宁可没主控也不接受落后节点」这种更严的策略留出口；默认（非严格）模式下
    store 落根本不是拒票理由，force 开关也就无从发力 —— 见 T-0295 的契约。
    """
    a = cluster_factory("a", strict_store_freshness=True)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url])
    assert wait_until(lambda: b.leader_id == a.node_id)

    class _FakeStore:
        def commit_seq(self):
            return 99

    cand = b._self_node()
    cand["last_store_seq"] = 1
    a.store = _FakeStore()
    a.config.allow_forced_promote = False
    try:
        code, body = a.handle_vote({"term": a.term + 5, "candidate": cand,
                                    "force": True})
        assert body.get("granted") is False
        assert body.get("reason") == "store_behind"
    finally:
        a.store = None


def test_hive_parser_exposes_promote_and_prefer():
    parser = hive.build_parser()
    for action in ("leader", "promote", "prefer"):
        args = parser.parse_args(["--dir", ".", "cluster", action])
        assert args.action == action
        assert args.func is hive.cmd_cluster
    args = parser.parse_args(["--dir", ".", "cluster", "promote", "--node", "fb98"])
    assert args.node == "fb98"
    args = parser.parse_args(["--dir", ".", "cluster", "start", "--leader"])
    assert args.leader is True


# --------------------------------------------------------------------------- #
# OSPF 式主控优先级：值大者优先、不抢占在位主控、0 = 不参选
# --------------------------------------------------------------------------- #

def test_priority_is_broadcast_in_self_node(cluster_factory):
    """优先级写在节点自述里随心跳广播 —— 这是它优于 preferred_leader 的地方：
    每台只需声明「我是几」，不需要在别人机器上再配一遍「谁是首选」。"""
    a = cluster_factory("a", leader_priority=2)
    assert a._self_node()["priority"] == 2
    assert a._self_node()["electable"] is True


def test_self_node_reports_hive_version(cluster_factory):
    """看板「集群」页的版本列来自节点自述，必须跟着 hive 版本走。

    以前这里写死 "1.0"，集群页永远显示 1.0，跟 `hive --version` 脱节，
    升级后也看不出谁还在跑旧代码。
    """
    a = cluster_factory("a")
    version = a._self_node()["version"]
    assert version == hc.CLUSTER_VERSION
    assert version == hive.VERSION, (version, hive.VERSION)
    assert version != "1.0"


def test_higher_priority_gets_shorter_delay(cluster_factory):
    """优先级高的等得更短，于是先发起选举、先当选。"""
    a = cluster_factory("a", leader_priority=1)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=5)
    assert wait_until(lambda: b.leader_id == a.node_id)
    # 双方都要在对方「活节点」表里，延迟才是在同一张表上算出来的
    assert wait_until(lambda: a._node_priority_locked(b.node_id) == 5)
    with a.lock:
        da = a._election_delay_locked()
    with b.lock:
        db = b._election_delay_locked()
    assert db < da, (da, db)


def test_same_priority_resolved_deterministically(cluster_factory):
    """T-0328：同优先级不再随机抢（CSMA/CD），改为**确定性**择优。

    原实现让两台同优先级机器随机退避、谁快谁当。那会撞车、要重选一轮，
    也无法回答"谁更强"。现在用 priority → link_speed → node_id 四级链，
    全集群对同一对候选算出同一个答案，于是不需要竞争。
    """
    a = cluster_factory("a", leader_priority=3)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=3)
    assert wait_until(lambda: b.leader_id == a.node_id, timeout=8)

    with a.lock, b.lock:
        # 双方对"谁更强"必须给出**相反**且唯一确定的结论
        a_beats_b = a._stronger_than_locked(a.node_id, b.node_id)
        b_beats_a = b._stronger_than_locked(b.node_id, a.node_id)
        assert a_beats_b != b_beats_a, "全集群口径必须恰好一个赢家"
        # T-0589：权重相同不抢在任主控；次级比较只用于无主时的择优。
        assert b._has_stronger_peer_locked() == ""

    # 主控消失后，剩下那台立刻接手（不需要凑票、不需要随机退避抢）
    a.stop()
    assert wait_until(lambda: b.role == "leader", timeout=8), \
        "主控消失后应立刻由剩下的节点接手"


def test_stronger_reachable_peer_blocks_self_election(cluster_factory):
    """T-0328 取代 T-0299 的「单票自封」防护：**更强的可达节点**让本机让位。

    T-0299 原先靠 quorum（成员 >1 时 1 票不能当选）挡住自封。T-0328 不再要求
    凑票（现场连续 382 次「未获多数」导致长期无主），改为择优：只要存在
    **比我更强且可达**的候选，本机就不上任；没有更强候选时（哪怕只剩自己，
    或者强的那些已经死了）本机直接当主 —— 主必须被选出来。
    """
    a = cluster_factory("a", leader_priority=1)
    assert wait_until(lambda: a.role == "leader")

    # 更强的可达节点（priority 9，last_seen 新鲜 → alive）在等位：本机让位
    with a.lock:
        a.nodes["0000-stronger"] = {
            "id": "0000-stronger", "name": "stronger",
            "url": "http://127.0.0.1:1", "electable": True, "priority": 9,
            "last_seen_epoch": time.time(), "incarnation": 1,
        }
        assert a._has_stronger_peer_locked() == "0000-stronger"
        a.role = "follower"
        a.leader_id = None
        a.leader_lease_until = 0.0
        a._leader_lost_at = 0.0
        a._next_election_at = 0.0
        a._last_election = 0.0
    assert a._start_election() is False, "有更强的可达节点时不该自封为主"
    assert a.role != "leader"

    # 那个更强的节点死了（超过 dead_timeout）：本机就是最强的，直接当主。
    # 这正是"主必须选出来"——不能因为票数不够就一直在无主状态。
    with a.lock:
        a.nodes["0000-stronger"]["last_seen_epoch"] = (
            time.time() - (a.config.dead_timeout + 5))
        a._next_election_at = 0.0
        a._last_election = 0.0
        a._leader_lost_at = 0.0
        assert a._has_stronger_peer_locked() == ""
    assert wait_until(lambda: a.role == "leader", timeout=5), \
        "更强的节点失联后，本机应当接手（不能永久无主）"


def test_highest_priority_claims_with_zero_delay(cluster_factory):
    """优先级最高的节点 0 延迟直接 CLAIM，其它节点让出窗口。"""
    a = cluster_factory("a", leader_priority=1)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=9)
    assert wait_until(lambda: b.leader_id == a.node_id)
    assert wait_until(lambda: a._node_priority_locked(b.node_id) == 9)
    with b.lock:
        assert b._election_delay_locked() == 0.0
    with a.lock:
        assert a._election_delay_locked() > 0.0


def test_health_not_blocked_by_long_lock(cluster_factory):
    """长操作持集群锁时，health 仍然秒回（走缓存快照）。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    a.health_payload()  # 先填充缓存

    import threading
    started = threading.Event()

    def hold_lock():
        with a.lock:
            started.set()
            time.sleep(1.0)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    assert started.wait(1.0)
    t0 = time.time()
    payload = a.health_payload()
    elapsed = time.time() - t0
    assert elapsed < 0.5, f"health 被主锁拖住了 {elapsed:.2f}s"
    assert payload["ok"] is True and payload.get("stale") is True
    t.join(timeout=2)


def test_priority_zero_never_starts_election(cluster_factory):
    """0 沿用 OSPF 的 DR priority 0 语义：这台不主动竞选主控。"""
    a = cluster_factory("a", leader_priority=1)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=0)
    assert wait_until(lambda: b.leader_id == a.node_id)
    with b.lock:
        assert b._election_delay_locked() == float("inf")


def test_all_zero_priority_still_elects_a_leader(cluster_factory):
    """全集群都是 0 时必须退化成人人 1。

    否则没有任何节点愿意发起选举，集群永远没有主控 —— 这种「全都配了 0」
    在真实环境里一定会发生（比如有人把优先级理解成「越小越优先」全填 0），
    死锁比不理解更糟。
    """
    a = cluster_factory("a", leader_priority=0)
    assert wait_until(lambda: a.role == "leader")
    with a.lock:
        assert a._election_delay_locked() < float("inf")


def test_higher_priority_preempts_sitting_leader(cluster_factory):
    """T-0589：权重 9 的后加入者能把权重 1 的在任主挤下来。"""
    a = cluster_factory("a", leader_priority=1)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=9)
    assert wait_until(lambda: b.leader_id == a.node_id)
    assert wait_until(lambda: b.role == "leader", timeout=10), \
        "权重更高者应抢占在任主控"
    assert wait_until(lambda: a.role == "follower", timeout=8)


def test_same_priority_does_not_preempt(cluster_factory):
    """权重相同时不抢在任主（避免重启/抖动引发换主风暴）。"""
    a = cluster_factory("a", leader_priority=3)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=3)
    assert wait_until(lambda: b.leader_id == a.node_id)
    time.sleep(1.0)   # 给足一个选举超时，让「想抢」的念头有时间发生
    assert a.role == "leader", "同权重不得抢占在任主控"
    assert b.role == "follower"


def test_lower_priority_cannot_preempt(cluster_factory):
    """低权重节点即使发现更强主，也只能 follower，不能反过来抢主。"""
    a = cluster_factory("a", leader_priority=9)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=2)
    assert wait_until(lambda: b.leader_id == a.node_id)
    time.sleep(1.0)
    assert a.role == "leader"
    assert b.role == "follower"
    with b.lock:
        assert b._has_stronger_peer_locked() == ""
        assert not b._outweighs_locked(a.node_id)


def test_priority_decides_next_election(cluster_factory):
    """主控真的消失之后，才按优先级选下一个 —— 这时高优先级那台接手。"""
    a = cluster_factory("a", leader_priority=1)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=9)
    assert wait_until(lambda: b.leader_id == a.node_id)

    a.stop()
    assert wait_until(lambda: b.role == "leader", timeout=10.0), \
        "高优先级节点应在新一轮选举里当选"


def test_hive_parser_exposes_priority():
    parser = hive.build_parser()
    args = parser.parse_args(["--dir", ".", "cluster", "priority"])
    assert args.action == "priority" and args.func is hive.cmd_cluster
    args = parser.parse_args(["--dir", ".", "cluster", "priority", "--priority", "2"])
    assert args.priority == 2
    args = parser.parse_args(["--dir", ".", "cluster", "serve", "--priority", "0"])
    assert args.priority == 0


# --------------------------------------------------------------------------- #
# OSPF DR priority 的取值域 0..255，以及 0 = 硬资格（不是「懒得先开口」）
# --------------------------------------------------------------------------- #

def test_priority_domain_is_0_to_255(cluster_factory):
    """OSPF 的 DR/BDR 接口优先级是 8bit：0..255，默认 1。"""
    assert (hc.MIN_LEADER_PRIORITY, hc.MAX_LEADER_PRIORITY,
            hc.DEFAULT_LEADER_PRIORITY) == (0, 255, 1)
    assert hc.normalize_leader_priority(None) == 1
    assert hc.normalize_leader_priority("abc") == 1
    assert hc.normalize_leader_priority(-7) == 0
    assert hc.normalize_leader_priority(999) == 255
    # 从 config.json / 环境变量 / 构造参数来的越界值都要被规整，不能混进排序
    a = cluster_factory("a", leader_priority=300)
    assert a.config.leader_priority == 255
    assert a._self_node()["priority"] == 255
    b = cluster_factory("b", seeds=[a.url], leader_priority=-3)
    assert b.config.leader_priority == 0


def test_cli_rejects_out_of_range_priority(cluster_factory, capsys):
    """CLI 要当场报错，不能把 300 静默当成 255 —— 输错得让人看见。"""
    cfg = cluster_factory("a").config
    assert hc._cmd_priority(cfg, 256, restart=False) == 2
    assert "0..255" in capsys.readouterr().err
    assert hc._cmd_priority(cfg, -1, restart=False) == 2
    assert cfg.leader_priority == 1, "被拒的值不能写进配置"


def test_serve_args_reject_out_of_range_priority():
    """serve/start --priority 也走同一道校验（ClusterError 会被 CLI 友好打印）。"""
    with pytest.raises(hc.ClusterError):
        hc._config_from_args(argparse.Namespace(priority=256))
    with pytest.raises(hc.ClusterError):
        hc._config_from_args(argparse.Namespace(priority=-1))


def test_abstaining_candidate_cannot_get_votes(cluster_factory):
    """0 是硬资格：集群侧要拒票，不能只靠候选人自己 delay=inf 自觉。

    老代码 / 配错的节点抢跑时，正优先级节点必须挡住它，否则照样凑够多数当上主控。
    """
    a = cluster_factory("a", leader_priority=2)          # 投票方
    b = cluster_factory("b", seeds=[a.url], leader_priority=0)  # 已弃权
    assert wait_until(lambda: b.leader_id == a.node_id)
    code, resp = a.handle_vote({"term": a.term + 1,
                                "candidate": b._self_node()})
    assert code == 200
    assert resp["granted"] is False
    assert resp["reason"] == "candidate_priority_zero"


def test_promote_refused_for_abstaining_node(cluster_factory):
    """人工 promote 也不越过硬资格，且要提前给出可照做的提示。"""
    a = cluster_factory("a", leader_priority=2)
    assert wait_until(lambda: a.role == "leader")
    b = cluster_factory("b", seeds=[a.url], leader_priority=0)
    assert wait_until(lambda: b.leader_id == a.node_id)
    code, resp = b.handle_promote({})
    assert code == 409 and resp["ok"] is False
    assert "priority=0" in resp["error"]
    assert "priority --priority 1" in resp["error"]
    assert b.role != "leader"


def test_preferred_pointing_at_abstaining_node_does_not_deadlock(cluster_factory):
    """preferred 指向一台弃权节点时，全集群不能一起给它让路空等。"""
    a = cluster_factory("a", leader_priority=2)
    b = cluster_factory("b", seeds=[a.url], leader_priority=0)
    assert wait_until(lambda: b.leader_id == a.node_id)
    assert wait_until(lambda: a._node_priority_locked(b.node_id) == 0)
    with a.lock:
        a.config.preferred_leader = b.node_id
        d_with = a._election_delay_locked()
        a.config.preferred_leader = ""
        d_without = a._election_delay_locked()
    assert d_with == d_without


def test_zero_jitter_still_orders_by_priority(cluster_factory):
    """election_jitter 为 0 时，优先级排序仍然有效（不靠随机数决胜负）。

    注意 T-0328 之后语义变了：无主时**优先级高的节点自己当主**，低优先级
    节点让位。所以本用例不再断言"b 尊 a 为主"，而是直接验证排序与让位。
    """
    a = cluster_factory("a", leader_priority=1)
    b = cluster_factory("b", seeds=[a.url], leader_priority=9)
    assert wait_until(lambda: b.leader_id is not None, timeout=8)
    a.config.election_jitter = 0.0
    b.config.election_jitter = 0.0

    with a.lock:
        a.role = "follower"
        a.leader_id = None
        a.leader_lease_until = 0.0
        a._leader_lost_at = 0.0
        a._next_election_at = 0.0
        a._last_election = 0.0
        da = a._election_delay_locked()
    with b.lock:
        b.role = "follower"
        b.leader_id = None
        b.leader_lease_until = 0.0
        b._leader_lost_at = 0.0
        b._next_election_at = 0.0
        b._last_election = 0.0
        db = b._election_delay_locked()

    # 高优先级（b, 9）立刻可竞选；低优先级（a, 1）让出窗口
    assert db == 0.0, f"最高优先级应当 0 延迟竞选，实际 {db}"
    assert da > 0.0, f"低优先级应当让位，实际 {da}"
    assert b._stronger_than_locked(b.node_id, a.node_id) is True
    assert a._stronger_than_locked(a.node_id, b.node_id) is False


# --------------------------------------------------------------------------- #
# 重启 / 启动自检 / 幽灵节点防护（2026-11-06 Windows 节点重启误报复盘）
# --------------------------------------------------------------------------- #

def test_startup_timeout_is_longer_on_windows(monkeypatch):
    """Windows 冷启动 > 8s 曾让 restart 误报失败；窗口要更长且可由 env 覆盖。"""
    monkeypatch.delenv("HIVE_CLUSTER_STARTUP_TIMEOUT", raising=False)
    monkeypatch.setattr(hc.os, "name", "nt")
    assert hc._startup_timeout() == 30.0
    monkeypatch.setattr(hc.os, "name", "posix")
    assert hc._startup_timeout() == 15.0
    monkeypatch.setenv("HIVE_CLUSTER_STARTUP_TIMEOUT", "45")
    assert hc._startup_timeout() == 45.0


def test_spawn_alive_but_slow_is_not_a_failure(monkeypatch, tmp_path):
    """自检窗口用尽但子进程仍活着 = 启动慢，不是失败，返回 0 且不再 spawn。"""
    cfg = hc.Config(state_dir=tmp_path / "st", name="slow",
                    host="127.0.0.1", port=0, advertise="127.0.0.1",
                    discover=False, hive_dir=tmp_path / "repo")

    class FakeProc:
        pid = 4242
        def poll(self):
            return None          # 一直活着

    monkeypatch.setattr(hc, "_local_health", lambda *a, **k: None)
    monkeypatch.setattr(hc, "_startup_timeout", lambda: 0.05)
    monkeypatch.setattr(hc.time, "sleep", lambda _s: None)
    monkeypatch.setattr(hc.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(hc, "_tail_text", lambda *a, **k: "ConnectionResetError noise")
    rc = hc._spawn_background(cfg, argparse.Namespace())
    assert rc == 0, "进程还活着却被判成启动失败，会导致调用方反复 restart"


def test_spawn_dead_process_is_a_failure(monkeypatch, tmp_path):
    """进程真的退了才返回非 0。"""
    cfg = hc.Config(state_dir=tmp_path / "st2", name="dead",
                    host="127.0.0.1", port=0, advertise="127.0.0.1",
                    discover=False, hive_dir=tmp_path / "repo2")

    class FakeProc:
        pid = 4343
        def poll(self):
            return 1

    monkeypatch.setattr(hc, "_local_health", lambda *a, **k: None)
    monkeypatch.setattr(hc.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(hc, "_tail_text", lambda *a, **k: "real traceback")
    assert hc._spawn_background(cfg, argparse.Namespace()) == 1


def test_http_handler_swallows_connection_reset(monkeypatch):
    """探活/旧连接断开抛 10054 时不能把 traceback 刷进日志（会被误读成崩溃）。"""
    Handler = hc.build_handler(object())

    def boom(self):
        raise ConnectionResetError(10054, "forcibly closed")

    monkeypatch.setattr(hc.BaseHTTPRequestHandler, "handle", boom)
    d = Handler.__new__(Handler)
    d.close_connection = False
    Handler.handle(d)          # 不该抛
    assert d.close_connection is True


def test_load_state_dedupes_same_url_ghost(cluster_factory):
    """磁盘里同一 URL 的两个身份，加载后只留一个，且不再指向被删的 leader。"""
    a = cluster_factory("dedupe")
    ghost = "ghost-old-id"
    real = a.node_id
    state_path = a.config.state_path
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "term": 62,
        "nodes": {
            real: {"id": real, "url": "http://10.0.0.9:8788",
                   "incarnation": 200, "name": "real"},
            ghost: {"id": ghost, "url": "http://10.0.0.9:8788",
                    "incarnation": 100, "name": "ghost"},
        },
        "leader_id": ghost,
        "leader_url": "http://10.0.0.9:8788",
        "leader_lease_until_epoch": 0.0,
    }), encoding="utf-8")

    cfg = hc.Config(state_dir=a.config.state_dir, name=a.config.name,
                    host="127.0.0.1", port=0, advertise="127.0.0.1",
                    discover=False, hive_dir=a.config.hive_dir)
    c2 = hc.Cluster(cfg)
    with c2.lock:
        # __init__ 之后 _put_self_node() 会用本机真实 URL 覆盖 self 记录，
        # 所以这里只验「幽灵被删 + leader 不再指向它」。
        assert ghost not in c2.nodes
        assert c2.leader_id != ghost
        # 再直接验一次去重本身：同 URL 只留一个身份。
        c2.nodes[real] = {"id": real, "url": "http://10.0.0.9:8788",
                          "incarnation": 200, "name": "real"}
        c2.nodes[ghost] = {"id": ghost, "url": "http://10.0.0.9:8788",
                           "incarnation": 100, "name": "ghost"}
        c2.leader_id = ghost
        c2._dedupe_node_urls_locked()
        urls = [str(r.get("url") or "").rstrip("/") for r in c2.nodes.values()]
        assert urls.count("http://10.0.0.9:8788") == 1, urls
        assert ghost not in c2.nodes
        assert c2.leader_id != ghost


def test_update_node_rejects_same_url_ghost(cluster_factory):
    """心跳把同 URL 的旧身份送回来时拒绝续命，避免 _adopt_leader touch 复活。"""
    a = cluster_factory("ghostguard")
    mine = {"id": "real-node", "url": "http://10.0.0.9:8788",
            "incarnation": 200, "name": "real"}
    ghost = {"id": "ghost-node", "url": "http://10.0.0.9:8788",
             "incarnation": 100, "name": "ghost"}
    with a.lock:
        assert a._update_node_locked(mine) is True
        assert a._update_node_locked(ghost) is False
        assert "ghost-node" not in a.nodes


# --------------------------------------------------------------------------- #
# 幽灵 leader 死循环（2026-11-09）：follower 互相喂 .103 的租约，谁都不选举
# --------------------------------------------------------------------------- #

def _offline_cluster(tmp_path, name="offline", **kw):
    """只要内存状态、不启 HTTP/后台循环，方便确定性地摆弄租约。"""
    cfg = hc.Config(
        state_dir=tmp_path / name, name=name,
        host="127.0.0.1", port=0, advertise="127.0.0.1",
        discover=False, hive_dir=tmp_path / "repo",
        election_min=kw.pop("election_min", 999.0),
        leader_lease=kw.pop("leader_lease", 5.0),
        **kw)
    return hc.Cluster(cfg)


def _ghost_record():
    return {"id": "ghost-103", "name": "laiweilideMacBook-Air",
            "url": "http://192.168.0.103:8788", "incarnation": 1794110903088,
            "priority": 1, "electable": True}


def test_restart_drops_stale_leader_even_with_live_lease(tmp_path):
    """磁盘里租约**还没过期**的幽灵主控，重启后也不能被读回内存。

    旧代码只在「租约过期」或「leader 是自己」时才清，于是手工改盘后一重启
    幽灵立刻复活 —— 操作手册里反复复发的正是这一条。
    """
    d = tmp_path / "stale"
    d.mkdir()
    (d / "state.json").write_text(json.dumps({
        "term": 2150,
        "leader_id": "ghost-103",
        "leader_url": "http://192.168.0.103:8788",
        "leader_lease_until_epoch": time.time() + 300,
        "nodes": {},
    }), encoding="utf-8")
    c = _offline_cluster(tmp_path, name="stale")
    assert c.leader_id is None
    assert c.leader_url is None
    assert c.leader_lease_until == 0.0


def test_follower_relay_cannot_reissue_ghost_lease(tmp_path):
    """转述只能传递同一个绝对到期时间，不能每跳重新签发 now+lease。"""
    c = _offline_cluster(tmp_path, name="relay")
    with c.lock:
        c.term = 100
        assert c._adopt_leader_locked(_ghost_record(), 100,
                                      refresh_lease=True) is True
        signed = c.leader_lease_until
        heartbeat_at = c._last_leader_heartbeat_at
        assert signed > time.time()
        assert heartbeat_at > 0
        time.sleep(0.05)
        for _ in range(6):
            relayed = dict(_ghost_record(),
                           lease_until_epoch=c.leader_lease_until)
            assert c._adopt_leader_locked(relayed, 100,
                                          refresh_lease=False) is True
            assert c.leader_lease_until <= signed, \
                "跟随者转述把幽灵租约往后推了"
            assert c._last_leader_heartbeat_at == heartbeat_at, \
                "转述被误当成主控本人心跳"


def test_ghost_leader_cleared_without_direct_heartbeat(tmp_path):
    """即使有人不断把租约撑长，没有主控本人心跳也必须判定为幽灵并清掉。"""
    c = _offline_cluster(tmp_path, name="ghostclear")
    with c.lock:
        c.term = 100
        c._adopt_leader_locked(_ghost_record(), 100, refresh_lease=True)
        assert c.leader_id == "ghost-103"
        c._last_leader_heartbeat_at = time.time() - 100
        c.leader_lease_until = time.time() + 100   # 互相喂出来的长租约
    c._maintenance_once()
    with c.lock:
        assert c.leader_id is None
        assert c.leader_lease_until == 0.0


def test_handle_heartbeat_signs_lease_only_for_real_leader(tmp_path):
    """只有 body.leader is True 的主控心跳能签租约；follower 互探不能。"""
    c = _offline_cluster(tmp_path, name="hb")
    peer = {"id": "peer-1", "name": "peer", "url": "http://127.0.0.1:9999",
            "incarnation": 10, "priority": 1, "electable": True}
    with c.lock:
        c.term = 10
        code, resp = c.handle_heartbeat(
            {"node": peer, "term": 10, "leader": False})
        assert code == 200
        assert resp["is_leader"] is False
        assert resp["node_id"] == c.node_id
        assert c.leader_lease_until == 0.0, "跟随者心跳不能签发租约"

        code, resp = c.handle_heartbeat(
            {"node": peer, "term": 10, "leader": True})
        assert code == 200
        assert c.leader_id == "peer-1"
        assert c.leader_lease_until > time.time()
        assert c._last_leader_heartbeat_at > 0


def test_reply_is_from_leader_distinguishes_real_and_relayed():
    """新版用 is_leader，老版本用 role 兜底；两者都不能把 follower 当主控。"""
    assert hc._reply_is_from_leader({"is_leader": True}) is True
    assert hc._reply_is_from_leader(
        {"is_leader": False, "leader": {"id": "ghost"}}) is False
    assert hc._reply_is_from_leader({"role": "leader"}) is True
    assert hc._reply_is_from_leader({"role": "follower"}) is False
    assert hc._reply_is_from_leader(None) is False


def test_register_reply_with_mismatched_leader_is_rejected(tmp_path):
    """「我 role=leader，但我认为 leader 是 .103」这种不一致状态不能灌回来。

    现场旧版本节点就是这样：自己短暂当选，leader_id 却仍被同伴快照带偏到
    已下线的 .103；它给 register 返回 200，新节点一注册就把幽灵读回磁盘。
    """
    c = _offline_cluster(tmp_path, name="mismatch")
    snap = {
        "term": 100, "role": "leader",
        "self": {"id": "peer-101", "url": "http://192.168.0.101:8788"},
        "leader": dict(_ghost_record(), lease_until_epoch=time.time() + 5),
        "nodes": [], "events": [], "progress": {}, "leases": {},
    }
    with c.lock:
        c.term = 100
        c._merge_snapshot_locked(snap, from_leader=True, sender_id="peer-101")
        assert c.leader_id is None
        assert c.leader_lease_until == 0.0
        # 换成「本人签发」的一致快照，正常采纳
        ok = dict(snap)
        ok["leader"] = {"id": "peer-101", "name": "peer",
                        "url": "http://192.168.0.101:8788",
                        "incarnation": 10,
                        "lease_until_epoch": time.time() + 5}
        c._merge_snapshot_locked(ok, from_leader=True, sender_id="peer-101")
        assert c.leader_id == "peer-101"


def test_leader_heartbeat_rejects_identity_mismatch(tmp_path):
    """用旧 node.json 的身份（声明 .103）从 .110 发主控心跳 —— 必须拒绝。

    现场最终取证：幽灵是 handle_heartbeat 的 `leader: True` 心跳写进来的，
    一台 192.168.0.110 的机器沿用旧 Mac 身份，url 指向早已下线的 .103。
    伪造身份的请求连 term 都不许推进，否则会把本机选举一遍遍打断。
    """
    c = _offline_cluster(tmp_path, name="spoof")
    ghost_node = dict(_ghost_record())
    with c.lock:
        c.term = 100
        c._become_leader_locked()
        assert c.role == "leader"
    code, resp = c.handle_heartbeat(
        {"node": ghost_node, "term": 9999, "leader": True},
        peer_ip="192.168.0.110")
    assert code == 200
    assert resp["term"] == 100
    with c.lock:
        assert c.term == 100, "伪造心跳推进了 term"
        assert c.role == "leader"
        assert c.leader_id == c.node_id
        assert "ghost-103" not in c.nodes
    # 来源 IP 与自述一致时才正常采纳
    c2 = _offline_cluster(tmp_path, name="spoof-ok")
    with c2.lock:
        c2.term = 100
        c2.handle_heartbeat(
            {"node": ghost_node, "term": 100, "leader": True},
            peer_ip="192.168.0.103")
        assert c2.leader_id == "ghost-103"


def test_node_url_host_matches_only_checks_ip_literals():
    assert hc._node_url_host_matches(
        "http://192.168.0.103:8788", "192.168.0.103") is True
    assert hc._node_url_host_matches(
        "http://192.168.0.103:8788", "192.168.0.101") is False
    assert hc._node_url_host_matches("http://127.0.0.1:8788", "127.0.0.1") is True
    assert hc._node_url_host_matches("http://192.168.0.9:8788",
                                     "::ffff:192.168.0.9") is True
    assert hc._node_url_host_matches("http://myhost.local:8788", "10.0.0.1") is True


def test_follower_snapshot_cannot_refresh_ghost_last_seen(tmp_path):
    """存活只认本机直接观测，不认跟随者转述的 last_seen。

    否则两台 follower 互相把幽灵刷成「刚刚」，它永远占一票，quorum 被抬高，
    选举就一直凑不够多数（现场 term 从 2170 一路涨到 2259）。
    """
    c = _offline_cluster(tmp_path, name="lastseen")
    ghost = dict(_ghost_record())
    with c.lock:
        c.term = 100
        assert c._update_node_locked(ghost, touch=True) is True
        stale = time.time() - 100
        c.nodes["ghost-103"]["last_seen_epoch"] = stale
        snap = {"term": 100,
                "nodes": [dict(ghost, last_seen_epoch=time.time())],
                "events": [], "progress": {}, "leases": {}}
        c._merge_snapshot_locked(snap, from_leader=False)
        assert abs(c.nodes["ghost-103"]["last_seen_epoch"] - stale) < 1
        # 主控本人发来的快照才有权刷新存活时间
        c._merge_snapshot_locked(snap, from_leader=True, sender_id="ghost-103")
        assert c.nodes["ghost-103"]["last_seen_epoch"] > stale + 50


def test_unreachable_leader_is_cleared_even_with_long_lease(tmp_path):
    """主控地址一直拨不通，就算租约被转述撑得很长也得清掉。"""
    c = _offline_cluster(tmp_path, name="unreachable")
    with c.lock:
        c.term = 100
        c._adopt_leader_locked(_ghost_record(), 100, refresh_lease=True)
        c._leader_fail_at = time.time() - 100
        c._last_leader_heartbeat_at = time.time()
        c.leader_lease_until = time.time() + 100
    c._maintenance_once()
    with c.lock:
        assert c.leader_id is None
        assert c.leader_lease_until == 0.0


def test_old_follower_replies_cannot_plant_ghost_leader(tmp_path, monkeypatch):
    """模拟现场：旧节点回复 role=follower、leader 指向已下线的 .103。"""
    c = _offline_cluster(tmp_path, name="oldreply")
    resp = {
        "ok": True, "term": 100, "role": "follower",
        "leader": dict(_ghost_record(), lease_until_epoch=time.time() + 5),
        "nodes": [], "events": [], "progress": {}, "leases": {},
    }
    monkeypatch.setattr(hc, "http_json", lambda *a, **k: (200, resp))
    with c.lock:
        c.term = 100
    c._peer_heartbeat(
        [{"id": "peer-101", "url": "http://192.168.0.101:8788"}], {})
    c._follower_heartbeat("http://192.168.0.103:8788", {})
    with c.lock:
        assert c.leader_id is None, "跟随者回复把幽灵主控种回来了"
        assert c.leader_lease_until == 0.0


# --------------------------------------------------------------------------- #
# 优先级写在 config.json 里：默认 1，想让某台优先当家就写 2
# --------------------------------------------------------------------------- #

def test_leader_priority_is_read_from_config_json(tmp_path, monkeypatch):
    """每台机器只改自己的 config.json 就能声明优先级，不用在别人机器上配。"""
    d = tmp_path / "cfg"
    d.mkdir()
    monkeypatch.delenv("HIVE_CLUSTER_PRIORITY", raising=False)

    def fresh():
        return hc.Config(state_dir=d, name="n", discover=False,
                         hive_dir=tmp_path / "repo")

    assert fresh().leader_priority == 1, "不写就是 OSPF 默认值 1"
    (d / "config.json").write_text(
        json.dumps({"leader_priority": 2}), encoding="utf-8")
    assert fresh().leader_priority == 2
    monkeypatch.setenv("HIVE_CLUSTER_PRIORITY", "7")
    assert fresh().leader_priority == 7, "环境变量优先于 config.json"


# --------------------------------------------------------------------------- #
# 配置来源：只有 state_dir/config.json 生效，仓库里那份仅告警
# --------------------------------------------------------------------------- #

def test_config_source_reports_shadow_config(tmp_path):
    """--dir 下存在 config.json 时，status 必须点明它不会被读取。"""
    state = tmp_path / "state"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "config.json").write_text("{}", encoding="utf-8")
    cfg = hc.Config(state_dir=state, name="n", hive_dir=repo)

    assert hc.effective_config_path(cfg) == state / "config.json"
    assert hc.ignored_config_path(cfg) == repo / "config.json"
    lines = hc.config_source_lines(cfg)
    assert str(state / "config.json") in lines[0]
    assert "不会被读取" in lines[1]
    assert str(repo / "config.json") in lines[1]


def test_config_source_without_shadow(tmp_path):
    """没有影子文件，或影子就是生效文件本身时，不该出现告警。"""
    cfg = hc.Config(state_dir=tmp_path, name="n", hive_dir=tmp_path)
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    assert hc.ignored_config_path(cfg) is None
    assert len(hc.config_source_lines(cfg)) == 1



# --------------------------------------------------------------------------- #
# T-0327：主锁饥饿（2026-11-10 现场：集群看似「没起来」，实则每 40s 卡 20s）
# --------------------------------------------------------------------------- #

def test_persist_locked_does_not_touch_disk(cluster_factory):
    """持主锁时只打脏标记，绝不写盘。

    现场根因之一：_persist_locked 在 self.lock 里直接 _write_json（state.json
    实测 521KB，一次 40ms+，ZFS 上还会撞 fsync）。选举路径每次持锁调它，
    心跳和 HTTP 全排队 —— 对外表现就是整个集群周期性无响应。
    """
    c = cluster_factory("a")
    state_path = c.config.state_path
    before = state_path.read_text(encoding="utf-8") if state_path.exists() else ""
    with c.lock:
        c._persist_locked()
        c._persist_locked()
        # 锁内不得发生任何磁盘写：文件内容必须与调用前一致
        after = state_path.read_text(encoding="utf-8") if state_path.exists() else ""
        assert after == before
        # 但状态必须标记为待落盘
        assert c._dirty is True


def test_persist_writes_outside_lock(cluster_factory):
    """真正的落盘由 _persist() 完成，且在释放主锁之后才写。"""
    c = cluster_factory("a")
    with c.lock:
        c._persist_locked()
    assert c._dirty is True
    c._persist(force=True)
    assert c._dirty is False
    assert c.config.state_path.exists()
    data = json.loads(c.config.state_path.read_text(encoding="utf-8"))
    assert data.get("node") == c.node_id


def test_store_seq_cache_never_blocks_on_store_lock(cluster_factory):
    """持有主锁读 store 位点时，绝不能去抢 store._lock。

    现场：补卡线程持 store 锁 18s，而 _self_node()/心跳响应在持主锁时
    commit_seq() —— 两把锁互等，整集群 20s 无响应。
    这里用「store 锁已被占住」模拟，_store_seq() 必须立即返回缓存值。
    """
    c = cluster_factory("a", store_enabled=True)
    c._commit_seq_cache = 7
    assert c._store_seq() == 7

    held = threading.Event()
    release = threading.Event()

    def hold_store_lock():
        with c.store._lock:
            held.set()
            release.wait(timeout=10)

    t = threading.Thread(target=hold_store_lock, daemon=True)
    t.start()
    assert held.wait(timeout=5)
    try:
        # store 锁被占住期间，持主锁读位点必须立刻返回（读缓存），不能卡
        started = time.monotonic()
        with c.lock:
            value = c._store_seq()
            payload = c._state_payload_locked()
        elapsed = time.monotonic() - started
        assert value == 7
        assert payload["node"] == c.node_id
        assert elapsed < 1.0, f"持主锁读位点被 store 锁拖住了 {elapsed:.2f}s"
    finally:
        release.set()
        t.join(timeout=5)


def test_stop_persists_latest_state(cluster_factory):
    """停机要强制落盘：离线视图（cluster status --json）靠 state.json。"""
    c = cluster_factory("a")
    assert wait_until(lambda: c.role == "leader", timeout=6)
    term = c.term
    c.stop()
    raw = json.loads(c.config.state_path.read_text(encoding="utf-8"))
    assert int(raw.get("term") or 0) >= term


def test_node_relocation_same_incarnation_is_accepted(cluster_factory):
    """真机换 IP（进程未重启）应自愈，而不是被身份校验永久拒之门外。

    现场：DESKTOP-IC6RTQ4 从 192.168.0.109 迁到 192.168.0.100，incarnation
    全程未变；旧代码只看 url 与来源 IP 是否一致，于是每 30s 丢一条
    「忽略伪造身份心跳」，该节点再也回不了成员表。
    """
    a = cluster_factory("a")
    # 登记成「来自别的 IP」的节点，incarnation 记下来
    rec = dict(a._self_node())
    rec.update({"id": "remote-1", "name": "remote", "port": 8788,
                "host": "10.9.9.9", "url": "http://10.9.9.9:8788",
                "incarnation": 123456789})
    with a.lock:
        a._update_node_locked(rec, touch=True)

    # 同一实例从新 IP 发心跳：自述 url 仍是旧地址
    body = {
        "node": dict(rec, url="http://10.9.9.9:8788", host="10.9.9.9"),
        "term": a.term,
        "leader": False,
    }
    code, resp = a.handle_heartbeat(body, peer_ip="10.9.9.50")
    assert code == 200
    with a.lock:
        got = a.nodes.get("remote-1") or {}
    # 登记地址被改写到请求来源 IP，成员表恢复正常
    assert got.get("url") == "http://10.9.9.50:8788", got.get("url")
    assert got.get("host") == "10.9.9.50"


def test_node_relocation_different_incarnation_still_rejected(cluster_factory):
    """换了实例（incarnation 不同）仍按伪造处理，身份校验不能因此放宽。"""
    a = cluster_factory("a")
    rec = dict(a._self_node())
    rec.update({"id": "remote-1", "name": "remote",
                "host": "10.9.9.9", "url": "http://10.9.9.9:8788",
                "incarnation": 111})
    with a.lock:
        a._update_node_locked(rec, touch=True)

    body = {
        # 冒充同一 id，但 incarnation 对不上 => 不是同一个进程
        "node": dict(rec, incarnation=222),
        "term": a.term,
        "leader": True,
    }
    code, resp = a.handle_heartbeat(body, peer_ip="10.9.9.50")
    assert code == 200
    with a.lock:
        got = a.nodes.get("remote-1") or {}
    # 地址不得被改写；也没资格签租约
    assert got.get("url") == "http://10.9.9.9:8788"
    assert a.leader_id != "remote-1"


def test_node_relocation_unknown_id_is_rejected(cluster_factory):
    """册上没有的 id，即便声明某 incarnation，也不能靠「迁移」混进成员表。"""
    a = cluster_factory("a")
    body = {
        "node": {"id": "stranger", "name": "stranger",
                 "host": "10.9.9.9", "url": "http://10.9.9.9:8788",
                 "incarnation": 123456789},
        "term": a.term,
        "leader": True,
    }
    code, resp = a.handle_heartbeat(body, peer_ip="10.9.9.50")
    assert code == 200
    with a.lock:
        assert "stranger" not in a.nodes
        assert a.leader_id != "stranger"


def test_node_relocation_is_idempotent_after_first_fix(cluster_factory):
    """迁移修好之后，对端仍每跳带旧地址 —— 不能每次都记一条「迁移」噪音。

    现场：旧进程只在上游广播前刷新 advertise，重启前会一直上报旧 IP。
    册上地址已是新值后就该当作普通心跳静默放行。
    """
    a = cluster_factory("a")
    rec = dict(a._self_node())
    rec.update({"id": "remote-1", "name": "remote", "port": 8788,
                "host": "10.9.9.9", "url": "http://10.9.9.9:8788",
                "incarnation": 123456789})
    with a.lock:
        a._update_node_locked(rec, touch=True)

    body = {"node": dict(rec), "term": a.term, "leader": False}
    # 第一次：真的迁移，留一条事件
    a.handle_heartbeat(body, peer_ip="10.9.9.50")
    with a.lock:
        events_after_first = [e for e in a.events if e.get("type") == "node_relocated"]
    assert len(events_after_first) == 1

    # 后续同地址心跳（对端仍带旧 url）：不得再产生事件
    for _ in range(3):
        a.handle_heartbeat(body, peer_ip="10.9.9.50")
    with a.lock:
        events_after_more = [e for e in a.events if e.get("type") == "node_relocated"]
        got = a.nodes.get("remote-1") or {}
    assert len(events_after_more) == 1, "重复迁移又记了事件，会变成新的日志噪音"
    assert got.get("url") == "http://10.9.9.50:8788"


# --------------------------------------------------------------------------- #
# T-0327：照 OSPF 邻居表修「僵尸占票池 → 永远选不出主」
# 现场：3 台真机 + 2 条僵尸记录 → quorum 4 → 连续 382 次「未获多数」
# --------------------------------------------------------------------------- #

def test_transcribed_unknown_node_gets_no_recency(cluster_factory):
    """转述进来的陌生节点不能「凭空当我刚见过它」。

    T-0327 真因：_update_node_locked 在 known is None 且
    trust_remote_seen=False 时写 `old_seen or _now()` —— 等于把一条从没
    联系过的记录标成「此刻还活着」，它于是稳稳占住票池，把 quorum 抬高。
    """
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader", timeout=6)
    with a.lock:
        before = a._quorum_locked()
        a._update_node_locked(
            {"id": "stranger", "name": "stranger", "url": "http://10.0.0.9:8788",
             "electable": True, "incarnation": 1,
             "last_seen_epoch": time.time()},
            touch=False, trust_remote_seen=False)
        rec = a.nodes.get("stranger") or {}
        assert float(rec.get("last_seen_epoch") or 0.0) == 0.0, \
            "转述来的陌生节点不该带「刚刚见过」的时间戳"
        assert a._quorum_locked() == before, "陌生节点不得抬高 quorum"
        assert "stranger" not in a._voter_ids_locked()


def test_dead_node_leaves_voter_pool(cluster_factory):
    """dead 节点不再占票位（OSPF：RouterDeadInterval 到期即出邻居表）。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader", timeout=6)
    far = time.time() - (a.config.dead_timeout + 5)
    with a.lock:
        a.nodes["gone"] = {
            "id": "gone", "name": "gone", "url": "http://10.0.0.7:8788",
            "electable": True, "priority": 1,
            "last_seen_epoch": far, "incarnation": 2,
        }
        assert "gone" not in a._voter_ids_locked()
        assert a._quorum_locked() == 1


def test_tombstoned_node_cannot_be_resurrected(cluster_factory):
    """被显式 leave 的节点立墓碑：心跳/转述都不能把它带回来。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader", timeout=6)
    with a.lock:
        a.nodes["dead-one"] = {
            "id": "dead-one", "name": "dead-one", "url": "http://10.0.0.6:8788",
            "electable": True, "priority": 1,
            "last_seen_epoch": time.time(), "incarnation": 5,
        }
        assert "dead-one" in a._voter_ids_locked()

    code, resp = a.handle_leave({"node_id": "dead-one"})
    assert code == 200 and resp["removed"] is True
    with a.lock:
        assert "dead-one" not in a.nodes
        assert a._tombstoned_locked("dead-one")

    # 同伴转述 + 直接心跳，都不许它复活
    a.handle_heartbeat({
        "node": {"id": "dead-one", "name": "dead-one",
                 "url": "http://10.0.0.6:8788", "electable": True,
                 "incarnation": 6, "last_seen_epoch": time.time()},
        "term": a.term, "leader": False,
    }, peer_ip="10.0.0.6")
    with a.lock:
        assert "dead-one" not in a.nodes, "墓碑期内不得被心跳复活"
        assert a._quorum_locked() == 1


def test_tombstone_expires_so_renamed_host_can_rejoin(cluster_factory):
    """墓碑有保留期：过了 TOMBSTONE_TTL 允许重新入网（防永久封死）。"""
    a = cluster_factory("a")
    with a.lock:
        a.nodes["old-box"] = {"id": "old-box", "name": "old-box",
                              "url": "http://10.0.0.5:8788", "electable": True,
                              "incarnation": 1, "last_seen_epoch": time.time()}
    a.handle_leave({"node_id": "old-box"})
    with a.lock:
        assert a._tombstoned_locked("old-box")
        # 把墓碑时间往前推过保留期
        a._tombstones["old-box"] = time.time() - (hc.TOMBSTONE_TTL_S + 10)
        assert not a._tombstoned_locked("old-box")
    assert a._update_node_locked(
        {"id": "old-box", "name": "old-box", "url": "http://10.0.0.5:8788",
         "electable": True, "incarnation": 9, "last_seen_epoch": time.time()},
        touch=True) is True


def test_zombie_majority_does_not_wedge_election(cluster_factory):
    """3 台真机 + 2 条僵尸，必须仍能选出主（现场死锁的复现）。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader", timeout=6)
    far = time.time() - (a.config.dead_timeout + 30)
    with a.lock:
        for i, nid in enumerate(("z1", "z2")):
            a.nodes[nid] = {"id": nid, "name": nid,
                            "url": f"http://10.0.0.{20+i}:8788",
                            "electable": True, "priority": 1,
                            "incarnation": 3, "last_seen_epoch": far}
        # 僵尸不进票池 → quorum 仍是 1（只有本机真实在线）
        assert a._quorum_locked() == 1, \
            "僵尸 dead 记录把 quorum 抬高就是死锁根因"
        a.role = "follower"
        a.leader_id = None
        a.leader_lease_until = 0.0
        a._leader_lost_at = 0.0
        a._next_election_at = 0.0
        a._last_election = 0.0
    assert a._start_election() is True, "僵尸不该阻止本机当选"
    assert a.role == "leader"


# --------------------------------------------------------------------------- #
# 优雅下线必须能立刻回网（2026-11-11 现场：Mac 从 fb98 面板消失一小时）
#
# 现场时序（fb98 的 cluster.log / state.json）：
#   13:59:56  Mac 优雅停机 → 给同伴发 resign + leave
#  13:59:56  fb98 收到 leave，把 Mac 立墓碑（operator leave）
#   13:59:59  Mac 换新 incarnation 重启，重新注册
#   14:00:00  fb98 的 handle_register 收下了，但 _update_node_locked 因墓碑
#            直接返回 False —— 注册接口仍回 200 ok，Mac 就是不进成员表
#   14:59:56  墓碑 TTL（1h）到期，Mac 才突然出现在 fb98 面板
#
# 结论：墓碑本来只该防「运维显式剔除后被转述灌回」，不该被优雅下线触发。
# --------------------------------------------------------------------------- #

def test_graceful_leave_does_not_tombstone(cluster_factory):
    """节点自己优雅退出（resign+leave）不能被立墓碑，否则重启后一小时进不来。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    rec = dict(a._self_node())
    rec.update({"id": "peer-mac", "name": "peer-mac", "host": "10.0.0.8",
                "url": "http://10.0.0.8:8788", "incarnation": 111})
    with a.lock:
        assert a._update_node_locked(rec, touch=True) is True

    # _leave_peers() 发的 body：带自己的自述记录 + node_id（=本机）
    body = {"node": dict(rec), "node_id": "peer-mac"}
    code, resp = a.handle_leave(body, peer_ip="10.0.0.8")
    assert code == 200 and resp["removed"] is True
    with a.lock:
        assert "peer-mac" not in a.nodes
        assert not a._tombstoned_locked("peer-mac"), \
            "优雅下线被误判成运维剔除：墓碑会挡掉重启后的合法回网"

    # 重启（新 incarnation）后必须能立刻回到成员表
    reborn = dict(rec, incarnation=222)
    code, resp = a.handle_register({"node": reborn})
    assert code == 200
    with a.lock:
        assert "peer-mac" in a.nodes, "重启后的合法注册被墓碑挡住了"
        assert (a.nodes["peer-mac"] or {}).get("incarnation") == 222


def test_operator_leave_still_tombstones(cluster_factory):
    """运维显式剔除（没有自述、只有 node_id）仍然立墓碑 —— 这条防线不能松。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    rec = dict(a._self_node())
    rec.update({"id": "zombie-1", "name": "zombie", "host": "10.0.0.7",
                "url": "http://10.0.0.7:8788", "incarnation": 7})
    with a.lock:
        assert a._update_node_locked(rec, touch=True) is True

    code, resp = a.handle_leave({"node_id": "zombie-1"})
    assert code == 200 and resp["removed"] is True
    with a.lock:
        assert "zombie-1" not in a.nodes
        assert a._tombstoned_locked("zombie-1"), "运维剔除必须立墓碑"


def test_register_reports_rejection_instead_of_fake_ok(cluster_factory):
    """注册被墓碑挡掉时不能回「已入网」——否则对端停止重试、面板上人间蒸发。

    现场（2026-11-11）：Mac 被墓碑挡住后，`handle_register` 连续返回
    200 {"ok": true}，注册方打印「已注册到主节点」，而主控节点表里没有它。
    这类「200 但不生效」比直接报错难查一个数量级。
    """
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    rec = dict(a._self_node())
    rec.update({"id": "blocked-1", "name": "blocked", "host": "10.0.0.6",
                "url": "http://10.0.0.6:8788", "incarnation": 5})
    # 运维显式剔除 → 墓碑
    with a.lock:
        a._update_node_locked(rec, touch=True)
    a.handle_leave({"node_id": "blocked-1"})

    code, resp = a.handle_register({"node": dict(rec, incarnation=6)})
    assert code == 200
    assert resp.get("accepted") is False, resp
    assert resp.get("reason") == "tombstoned", resp
    with a.lock:
        assert "blocked-1" not in a.nodes

    # 正常节点仍回 accepted=True（别把这条防线做成一律拒绝）
    ok = dict(rec, id="fresh-1", name="fresh", host="10.0.0.5",
              url="http://10.0.0.5:8788", incarnation=9)
    code, resp = a.handle_register({"node": ok})
    assert code == 200 and resp.get("accepted") is True, resp
    with a.lock:
        assert "fresh-1" in a.nodes


# --------------------------------------------------------------------------- #
# 主控「一键节点升级」的下发落地端：只有主控能触发
# --------------------------------------------------------------------------- #
def test_upgrade_trigger_rejects_non_leader(cluster_factory):
    """非主控不能远程触发升级 —— 否则任何成员都能改写别人的代码仓。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    with a.lock:
        a.leader_id = "boss-1"
        a.role = "follower"
    code, resp = a.handle_upgrade_trigger({"requester": "stranger",
                                           "version": "0.16.02"})
    assert code == 403 and resp["ok"] is False
    assert "只有主控" in resp["error"]


def test_upgrade_trigger_accepts_leader_request(cluster_factory, monkeypatch):
    """主控发起的请求被接纳，并把 target 原样记进事件。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")

    called = {}

    class FakeHive:
        def __init__(self, *a, **kw):
            pass

        def cmd_upgrade(self, action, **kw):
            called["action"] = action
            called.update(kw)
            return 0

    monkeypatch.setattr(hive, "Hive", FakeHive)
    with a.lock:
        a.leader_id = a.node_id
    code, resp = a.handle_upgrade_trigger(
        {"requester": a.node_id, "version": "0.16.02", "yes": True})
    assert code == 200 and resp["ok"] is True
    assert called["action"] == "apply"
    assert resp["target"] == "0.16.02"
    with a.lock:
        assert any(e.get("type") == "upgrade.applied" for e in a.events)


def test_self_restart_helper_script_is_valid(cluster_factory):
    """升级后自重启的 helper 必须：清 stopped 标记、SIGTERM 自身、无人托管才 start。

    现场风险：生产机（fb98）的 hived 挂在 daemon(8) `-r` 下，进程一死它就拉起
    新的。helper 若再无条件起一份，第二个进程抢不到端口还会打开同一个 sqlite。
    另外 `cluster stop` 会写 stopped 标记，托管方拉起的新进程看到它会以为
    「用户要停机」—— 所以 helper 只做 SIGTERM，并且先清掉标记。
    """
    a = cluster_factory("a")
    captured = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            captured["argv"] = argv
            captured["kw"] = kw

    monkeypatch_popen = hc.subprocess.Popen
    hc.subprocess.Popen = FakePopen
    try:
        assert a._schedule_self_restart(delay=2.0) is True
    finally:
        hc.subprocess.Popen = monkeypatch_popen

    script = captured["argv"][-1]
    compile(script, "<self-restart>", "exec")   # 语法必须成立
    assert "stopped" in script, "没清 stopped 标记，托管方拉起的进程会以为要停机"
    assert f"os.kill({os.getpid()}, 15)" in script, "应当只 SIGTERM 自己"
    assert "cluster', 'start'" in script or '"cluster", "start"' in script
    assert "cluster', 'stop'" not in script, "不要用 cluster stop（会写 stopped 标记）"
    # 必须脱离当前会话，否则父进程一死 helper 陪葬
    assert captured["kw"].get("start_new_session") is True or \
        "creationflags" in captured["kw"]


def test_upgrade_trigger_rejects_arbitrary_requester_when_self_is_leader(
        cluster_factory, monkeypatch):
    """本机是主控时，也不能接受**任意** requester —— 否则默认无 token 的
    局域网里，谁都能拿一个假 id 让主控改写自己的代码仓。"""
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    called = []
    monkeypatch.setattr(hive, "Hive",
                        lambda *x, **kw: type("H", (), {
                            "cmd_upgrade": lambda self, *a, **kw:
                                called.append(1) or 0})())
    code, resp = a.handle_upgrade_trigger(
        {"requester": "somebody-else", "version": "0.16.02"})
    assert code == 403
    assert not called, "非法 requester 竟然触发了升级"


def test_upgrade_trigger_skip_apply_only_schedules_restart(cluster_factory,
                                                           monkeypatch):
    """`skip_apply` 只安排重启，不跑第二次 apply。

    主控自己那一行走「本地快进 + 请本机 hived 重启」：若不区分，第二次 apply
    只会回「已是最新版本」，而重启被静默丢掉 —— 加了 --restart 却只有子节点
    生效，这种半生效最难查。
    """
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    called = []
    monkeypatch.setattr(hive, "Hive", lambda *x, **kw: type("H", (), {
        "cmd_upgrade": lambda self, *a, **kw: called.append(1) or 0})())
    monkeypatch.setattr(a, "_schedule_self_restart", lambda **kw: True)

    code, resp = a.handle_upgrade_trigger(
        {"requester": a.node_id, "skip_apply": True, "restart": True})
    assert code == 200 and resp["ok"] is True
    assert resp["skipped_apply"] is True
    assert resp["restart_scheduled"] is True
    assert not called, "skip_apply 仍然跑了 apply"


def test_follower_lease_never_exceeds_record(cluster_factory):
    """本机记的主控租约不得晚于节点表里那条记录的到期时间。

    现场（0.16.03 心跳降频后）：3 节点杀掉主控，剩下两台 10 秒后仍认为它
    活着，从不发起选举 —— 因为本进程曾在还是 leader 时把
    `leader_lease_until` 续到 now+lease，退回 follower 后这个值留在原处，
    `now > leader_lease_until` 永远不成立。维护循环里必须把它收敛到记录值。
    """
    a = cluster_factory("a")
    assert wait_until(lambda: a.role == "leader")
    rec = dict(a._self_node())
    rec.update({"id": "ghost-leader", "name": "ghost", "host": "10.0.0.4",
                "url": "http://10.0.0.4:8788", "incarnation": 3,
                "lease_until_epoch": time.time() - 30})
    with a.lock:
        a._update_node_locked(rec, touch=True)
        a.leader_id = "ghost-leader"
        a.leader_url = "http://10.0.0.4:8788"
        a.role = "follower"
        # 模拟「曾为 leader」留下的、远在未来的租约
        a.leader_lease_until = time.time() + 999
    a._maintenance_once()
    with a.lock:
        assert a.leader_id != "ghost-leader", "过期的幽灵主控没被清掉"


# --------------------------------------------------------------------------- #
# 0.16.05：空闲期流量（心跳不再搬全量状态）
# --------------------------------------------------------------------------- #

def _hb_peer(c, nid="p1"):
    return {"id": nid, "name": nid, "url": "http://127.0.0.1:9999",
            "incarnation": 1}


def test_state_digest_is_content_based_and_stable():
    """摘要只看内容，与字典插入顺序无关；内容一变摘要就变。"""
    p = {"T-1": {"state": "running", "gen": 3}}
    l = {"T-1": {"gen": 2, "agent": "a"}}
    d1 = hc._state_digest(p, l)
    d2 = hc._state_digest({"T-1": {"gen": 3, "state": "running"}},
                          {"T-1": {"agent": "a", "gen": 2}})
    assert d1 == d2, "同样内容（键序不同）必须得到同一摘要"
    assert d1 != hc._state_digest({"T-1": {"state": "done", "gen": 3}}, l)


def test_heartbeat_matching_digest_skips_full_state(cluster_factory):
    """核心回归：请求方摘要与本机一致时，心跳响应不带 progress/leases。

    0.16.04 之前用 `changed = req_gen != self.generation`，而 generation 是
    各节点本地自增计数器（现场四台 607万/300万/1056万/42万），跨节点恒不
    相等 → 每次心跳都回 40-50KB 全量状态，空闲期稳定吃 ~600KB/s。
    """
    c = cluster_factory("a")
    with c.lock:
        c.progress["T-1"] = {"task": "T-1", "state": "running", "gen": 2,
                             "updated_epoch": time.time()}
        c.leases["T-1"] = {"task": "T-1", "gen": 1,
                           "lease_until_epoch": time.time() + 60,
                           "updated_epoch": time.time()}
        sd = hc._state_digest(c.progress, c.leases)
    body = {"node": _hb_peer(c), "term": c.term, "leader": False,
            "sd": sd, "events_since": time.time() - hc.EVENT_WINDOW_S}
    code, resp = c.handle_heartbeat(body, peer_ip="127.0.0.1")
    assert code == 200 and resp["ok"]
    assert resp["progress"] == {} and resp["leases"] == {}
    # 摘要不同 / 旧节点不带 sd：仍回全量，滚动升级不丢状态。
    body["sd"] = "stale-digest"
    _, resp2 = c.handle_heartbeat(body, peer_ip="127.0.0.1")
    assert resp2["progress"] and resp2["leases"]
    _, resp3 = c.handle_heartbeat(
        {"node": _hb_peer(c, "p2"), "term": c.term, "leader": False,
         "event_seq": 0}, peer_ip="127.0.0.1")
    assert resp3["progress"] and resp3["leases"], "旧节点必须仍拿到全量"


def test_heartbeat_events_are_windowed(cluster_factory):
    """事件只回最近窗口内的；空闲期（无新事件）响应里 events 恒为空。

    旧实现按 event_seq 增量，但 seq 是各机本地计数器、切主还会重置，合并
    进来的事件 seq 来自四面八方，于是 `ev.seq > req_seq` 恒真，每拍重发
    120 条 ~32KB。
    """
    c = cluster_factory("a")
    with c.lock:
        sd = hc._state_digest(c.progress, c.leases)
        c._emit_locked("task_progress", message="刚发生")
    body = {"node": _hb_peer(c), "term": c.term, "leader": False,
            "sd": sd, "events_since": time.time() - hc.EVENT_WINDOW_S}
    _, fresh = c.handle_heartbeat(body, peer_ip="127.0.0.1")
    assert any(e["message"] == "刚发生" for e in fresh["events"])
    # 把事件时间戳推到窗口外 = 长时间没有新事件
    with c.lock:
        for ev in c.events:
            ev["epoch"] = time.time() - hc.EVENT_WINDOW_S - 1
    body["events_since"] = time.time() - hc.EVENT_WINDOW_S
    _, idle = c.handle_heartbeat(body, peer_ip="127.0.0.1")
    assert idle["events"] == [], "空闲期不应重复下发历史事件"


def test_heartbeat_nodes_are_slim(cluster_factory):
    """心跳响应里的节点记录不带展示用的大块静态字段（尤其 agents）。"""
    c = cluster_factory("a")
    with c.lock:
        c.nodes["big"] = {"id": "big", "name": "big",
                          "url": "http://127.0.0.1:9998", "incarnation": 2,
                          "agents": [{"name": "x"}] * 40,
                          "hive_dir": "/somewhere", "hostname": "h",
                          "pid": 123, "started_at": "t", "joined_at": "t",
                          "capabilities": ["a"], "cluster_id": "hive",
                          "protocol": 1, "last_seen_epoch": time.time()}
        sd = hc._state_digest(c.progress, c.leases)
    _, resp = c.handle_heartbeat(
        {"node": _hb_peer(c), "term": c.term, "leader": False,
         "sd": sd, "events_since": time.time() - hc.EVENT_WINDOW_S},
        peer_ip="127.0.0.1")
    big = next(n for n in resp["nodes"] if n["id"] == "big")
    for key in hc.HEARTBEAT_NODE_SKIP_KEYS:
        assert key not in big, f"心跳不该下发 {key}"
    # /api/cluster/state 的完整快照仍保留这些字段（看板要用）。
    assert c.snapshot()["nodes"]
    assert any(n.get("agents") for n in c.snapshot()["nodes"] if n["id"] == "big")


def test_far_future_lease_does_not_pin_heartbeats(cluster_factory):
    """一条远期租约若长时间没续，不该把心跳永久钉在 1s。

    现场 T-0332 的 lease_until 比当前时间晚 6 小时、updated_epoch 却是两
    小时前，旧 _has_active_work_locked 只看 `lease_until > now` → 恒为 True，
    0.16.03 的空闲降频永远不生效。
    """
    c = cluster_factory("a")
    with c.lock:
        c.leases["T-0332"] = {
            "task": "T-0332", "released": False,
            "lease_until_epoch": time.time() + 6 * 3600,
            "updated_epoch": time.time() - 2 * 3600,
        }
        assert c._has_active_work_locked() is False
        assert c._heartbeat_interval_now() == c.config.idle_heartbeat_interval
        # 正在续租的活儿仍走活跃档
        c.leases["T-0332"]["updated_epoch"] = time.time()
        assert c._has_active_work_locked() is True
        assert c._heartbeat_interval_now() == c.config.heartbeat_interval


def test_chat_sync_backs_off_when_idle(cluster_factory):
    """留言同步空闲退避到 5s，有新留言回到 2s。"""
    c = cluster_factory("a")
    assert c._chat_sync_interval() == hc.CHAT_SYNC_IDLE_S
    c.handle_chat_post({"text": "有人在说话", "from": "human"})
    assert c._chat_sync_interval() == hc.CHAT_SYNC_FAST_S


# --------------------------------------------------------------------------- #
# T-0562：死主控 + role/leader_id 不自洽 → 幽灵主控根治
# --------------------------------------------------------------------------- #

def test_dead_mac_priority2_cannot_be_resigned_by_relay(tmp_path):
    """现场复现：prio=2 的 mac 已关机（dead），prio=20 的 fb98 不能被它压住。

    旧代码里，一台自称 leader 却把 leader_id 指向死 mac 的机器（现场 0.101）
    会用 leader=True 心跳替死 mac 续租；mac 的节点记录被刷回 alive，租约每拍
    续到 now+lease，于是活着的 fb98(prio=20) 永远给死主让位、无人再选主。
    修复后：status=dead 的主控不得被采纳/代签，role=leader 不自洽时自愈。
    """
    c = _offline_cluster(tmp_path, name="deadmac", leader_lease=0.7)
    dead_mac = {"id": "laiweilideMacBook-Air-20c3af99",
                "name": "laiweilideMacBook-Air",
                "url": "http://192.168.0.104:8788",
                "incarnation": 1795688076956, "priority": 2, "electable": True}
    with c.lock:
        c.term = 3961
        c._update_node_locked(dead_mac, touch=True)
        # mac 昨天就关机了：last_seen 停在过去，已经被判 dead
        c.nodes[dead_mac["id"]]["last_seen_epoch"] = time.time() - 86400
        c.nodes[dead_mac["id"]]["last_seen"] = hc._iso(time.time() - 86400)
        assert c._node_status_locked(c.nodes[dead_mac["id"]]) == "dead"

        # 同伴试图把它当主控续租（refresh_lease=True）——必须被拒绝
        claim = dict(dead_mac, lease_until_epoch=time.time() + 5)
        before = c.leader_id
        assert c._adopt_leader_locked(claim, c.term,
                                      refresh_lease=True) is False
        assert c.leader_id == before, "死主控不能被重新签租复活"
        assert c.leader_lease_until == 0.0

    # role=leader 但 leader_id 指向死 mac：维护循环后必须自愈为本机
    with c.lock:
        c.role = "leader"
        c.leader_id = dead_mac["id"]
        c.leader_url = dead_mac["url"]
        c._maintenance_once()
    with c.lock:
        assert c.leader_id == c.node_id, "role=leader 时 leader_id 必须是本机"
        assert c.leader_url == c.url


# ---------------------------------------------------------------- 声誉影子（T-0890）
def _shadow(scores, path, budget_ms=50.0):
    return hive.RepShadow(scores=dict(scores), path=path, budget_ms=budget_ms)


def test_rep_shadow_disabled_writes_nothing(tmp_path, monkeypatch):
    log = tmp_path / "rep-shadow.jsonl"
    monkeypatch.setenv("HIVE_REP_SHADOW_LOG", str(log))
    monkeypatch.delenv("HIVE_REP_SHADOW", raising=False)
    assert hive.rep_shadow_enabled() is False
    # 关闭时调用方连对象都不建：这里模拟 cmd_dispatch 的分支
    shadow = hive.RepShadow() if hive.rep_shadow_enabled() else None
    assert shadow is None
    assert not log.exists(), "关着开关还写盘，等于白算一遍"


def test_rep_shadow_enabled_writes_one_row_with_all_fields(tmp_path):
    log = tmp_path / "rep-shadow.jsonl"
    shadow = _shadow({"a1": 30, "a2": 10}, log)
    out = shadow.note("T-0001", ["a1", "a2"], "a2", {})
    assert out["sampled"] is True
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"ts", "tid", "real_pick", "shadow_pick", "changed", "reason", "candidates"}
    assert row["tid"] == "T-0001"
    assert row["changed"] is True and row["shadow_pick"] != row["real_pick"]
    assert all(c["agent"].startswith("agent-") for c in row["candidates"])


def test_rep_shadow_never_changes_real_winner(tmp_path):
    cands = ["alpha", "beta", "gamma"]
    planned = {"alpha": 1, "beta": 0, "gamma": 0}
    real = sorted(cands, key=lambda n: (planned.get(n, 0), 0, n))[0]
    shadow_pick = hive.rep_shadow_pick(cands, {"alpha": 0, "beta": 99, "gamma": 1}, planned)
    assert real == "beta"          # 真实排序：负载优先
    assert shadow_pick == "beta"   # 这里刚好同一个人
    shadow_pick2 = hive.rep_shadow_pick(["alpha", "gamma"], {"alpha": 0, "gamma": 99}, {})
    assert shadow_pick2 == "gamma"  # 影子会换人，但真实 cands 原样没动
    assert cands == ["alpha", "beta", "gamma"]


def test_rep_shadow_degrades_over_budget(tmp_path):
    log = tmp_path / "rep-shadow.jsonl"
    shadow = _shadow({"a1": 30, "a2": 10}, log, budget_ms=0.0)  # 任何耗时都算超
    shadow.note("T-0001", ["a1", "a2"], "a2", {})
    assert shadow.degraded is True
    kinds = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert any(row.get("kind") == "degraded" for row in kinds), "降级必须留一条告警行"
    sampled = [shadow.note("T-000%d" % i, ["a1", "a2"], "a2", {})["sampled"] for i in range(2, 12)]
    assert sampled.count(True) == 1, "降级后每 10 次才采 1 次"
    assert shadow.stats()["degraded"] is True


def test_rep_shadow_masks_agent_names(tmp_path):
    log = tmp_path / "rep-shadow.jsonl"
    shadow = _shadow({"secret-host-01": 5}, log)
    shadow.note("T-0001", ["secret-host-01"], "secret-host-01", {})
    text = log.read_text(encoding="utf-8")
    assert "secret-host-01" not in text, "内部账户名不许落盘，脱敏要在写入前做"
    assert hive.mask_agent("secret-host-01").startswith("agent-")
    assert hive.mask_agent("secret-host-01") == hive.mask_agent("secret-host-01")


def test_rep_shadow_empty_snapshot_says_no_snapshot(tmp_path):
    log = tmp_path / "rep-shadow.jsonl"
    shadow = _shadow({}, log)
    shadow.note("T-0001", ["a1"], "a1", {})
    row = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert row["reason"] == "no-snapshot"
    assert row["changed"] is False


def _dispatch_json(hive_dir, capsys):
    capsys.readouterr()
    hive.Hive(str(hive_dir)).cmd_dispatch(as_json=True)
    return json.loads(capsys.readouterr().out)


def test_rep_shadow_dispatch_keeps_winner(world, tmp_path, monkeypatch, capsys):
    """走真 cmd_dispatch：开关前后 winner 逐张一致，开关关着连快照都不读。

    前面的用例是拿排序逻辑单测的缩影，这一条才钉卡面要求的那种一致性——
    影子算得再热闹，派出去的人不能变，也不能在关着的时候偷偷读盘。
    """
    world.add_agent("a1", repos={"hive": world.code_clone("a1")})
    world.add_agent("a2", repos={"hive": world.code_clone("a2")})
    world.add_task("T-0001", repo="hive", paths=["x.py"])
    log = tmp_path / "rep-shadow.jsonl"
    snapshot = tmp_path / "rep-snapshot.json"
    snapshot.write_text(json.dumps({"agents": {"a1": {"score": 1},
                                               "a2": {"score": 99}}}),
                        encoding="utf-8")
    monkeypatch.setenv("HIVE_REP_SHADOW_LOG", str(log))
    monkeypatch.setenv("HIVE_REP_SNAPSHOT", str(snapshot))
    monkeypatch.delenv("HIVE_REP_SHADOW", raising=False)

    reads = []
    real_load = hive.load_rep_scores

    def _spy(*args, **kwargs):
        reads.append(1)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(hive, "load_rep_scores", _spy)

    off = _dispatch_json(world.hive1, capsys)
    assert off["rep_shadow"] == {"enabled": False}
    assert not log.exists(), "关着开关还写日志就是「先算了再丢掉」"
    assert reads == [], "关着开关还读快照，短路就白写了"
    assert len(off["plan"]) == 1, off

    monkeypatch.setenv("HIVE_REP_SHADOW", "1")
    on = _dispatch_json(world.hive1, capsys)
    # 影子只做对照：派给谁、派几张，开关前后必须一模一样
    assert [(p["task"], p["agent"]) for p in on["plan"]] == \
        [(p["task"], p["agent"]) for p in off["plan"]]

    rows = [json.loads(line) for line in
            log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["real_pick"] == hive.mask_agent(off["plan"][0]["agent"])
    assert row["shadow_pick"] == hive.mask_agent("a2"), "快照里 a2 分高，影子该选它"
    assert row["changed"] is True
    stats = on["rep_shadow"]
    assert stats["enabled"] is True and stats["total"] == 1 and stats["changed"] == 1

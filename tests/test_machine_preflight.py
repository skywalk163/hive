"""T-0601：claim **前**机器预检 + 派单硬过滤 + store 锁上二次复核（止血）。

背景（为什么要这一卡）：T-0600 只把机器条件写进了卡面，真正造成损失的是
**领取发生在校验之前** —— worker 抢卡 = `git push claim/<tid>`，push 成功即
归属，此时已经 checkout / 建 worktree / `sync_main`；大文件仓一旦 fetch，
网络和磁盘就已经付出去了，事后再 release 也收不回。

本文件钉住的契约（每条都能反跑）：

1. **不满足 → 原地不动**：远端没有 `claim/<tid>`、本地没有 worktree、
   没有代码仓 fetch 痕迹，且 skip 记录里带具体 reasons；
2. **满足 → 正常领取**（claim 分支出现、worktree 建好、卡照常跑完）；
3. **`HIVE_MACHINE_PREFLIGHT=0` → 回退到旧行为**（只剩总控过滤，worker 照领）；
4. **store 通道 409 分支**：机器不符时 `Store.claim` 抛 `E_MACHINE_MISMATCH`
   且**租约未被写入**（`claim_info` 仍为 None、op 日志不增长）；
5. **总控硬过滤**：`pending_matcher` 的 machine 维度不满足直接不进候选集，
   `dispatch` 的 skip 原因点名缺哪个键；
6. **红线**：机器不合格 ≠ 卡有问题 —— 全程不改卡面 state/owner，
   也不把卡标 blocked/failed/shelved。

关于「没有副作用」怎么断言：夹具的协调仓是**裸仓**（`world.hive_origin`），
`git --git-dir <bare> for-each-ref` 直接看远端引用 —— 预检失败时那里必须
一个 `claim/`、`res/`、`status/` 分支都不多。代码仓同理用 `world.code_refs()`。
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

import hive
import hive_machine
import pending_matcher as pm
from hive_store import Store, StoreError


# --------------------------------------------------------------------------- #
# 夹具：带机器条件的卡 / 带机器声明的 agent
# --------------------------------------------------------------------------- #

def _machine_card(tid: str = "T-0701", machine=("gpu>=24",), **kw) -> dict:
    card = {"id": tid, "title": "训练卡", "repo": "hive", "state": "ready",
            "owner": None, "priority": "P1", "needs": [], "paths": ["src/"],
            "depends_on": []}
    if machine:
        card["machine_requirements"] = list(machine)
    card.update(kw)
    return card


def _machine_agent(**kw) -> dict:
    agent = {"name": "win10", "host": "win10", "mode": "exec",
             "abilities": ["code"], "capabilities": ["windows"],
             "repos": {"hive": "G:/w/hive"}}
    agent.update(kw)
    return agent


@pytest.fixture()
def skip_log(tmp_path, monkeypatch) -> Path:
    """把 skip 记录钉到临时文件：绝不往开发机真实的 ~/.hive 里写。"""
    p = tmp_path / "skip.jsonl"
    monkeypatch.setenv(hive.SKIP_LOG_ENV, str(p))
    return p


# --------------------------------------------------------------------------- #
# 1. 预检内核（纯函数，零副作用）
# --------------------------------------------------------------------------- #

def test_preflight_passes_card_without_machine_field():
    """没有 machine_requirements 的卡：恒通过，行为与今天完全一致（红线）。"""
    ok, reasons = hive.machine_preflight({"id": "T-1", "repo": "hive"},
                                         {"name": "a"})
    assert ok is True and reasons == []


def test_preflight_blocks_when_gpu_too_small():
    ok, reasons = hive.machine_preflight(
        _machine_card(), {"name": "a", "gpu": "9"})
    assert ok is False
    assert reasons and "gpu>=24" in reasons[0] and "9" in reasons[0]


def test_preflight_passes_when_gpu_enough():
    assert hive.machine_preflight(_machine_card(), {"name": "a", "gpu": "48"})[0] is True


def test_preflight_undeclared_key_never_blocks():
    """软口径：机器没声明的键不拦（与 verify_requires 一致，否则队列会被卡死）。"""
    ok, _ = hive.machine_preflight(_machine_card(machine=("os=linux",)),
                                   {"name": "a"})
    assert ok is True


def test_preflight_artifacts_on_is_hard():
    card = _machine_card(machine=("artifacts_on=fb98-dsh",))
    assert hive.machine_preflight(card, {"name": "fb98-dsh"})[0] is True
    ok, reasons = hive.machine_preflight(card, {"name": "win10"})
    assert ok is False and "fb98-dsh" in reasons[0]


def test_preflight_switch_off_always_passes(monkeypatch):
    """`HIVE_MACHINE_PREFLIGHT=0`：预检整条关掉（只保留总控过滤，排障用）。"""
    monkeypatch.setenv(hive.MACHINE_PREFLIGHT_ENV, "0")
    ok, reasons = hive.machine_preflight(_machine_card(), {"name": "a", "gpu": "9"})
    assert ok is True and reasons == []
    for value in ("false", "no", "off", "FALSE"):
        monkeypatch.setenv(hive.MACHINE_PREFLIGHT_ENV, value)
        assert hive.machine_preflight_enabled() is False
    monkeypatch.setenv(hive.MACHINE_PREFLIGHT_ENV, "1")
    assert hive.machine_preflight_enabled() is True


def test_preflight_does_not_raise_on_broken_card(skip_log):
    """卡面机器条件写坏了：预检按放行处理，绝不把整条队列判死。"""
    ok, _ = hive.machine_preflight(
        {"id": "T-1", "machine_requirements": ["gpuu>=24"]}, {"name": "a"})
    assert ok is True


# --------------------------------------------------------------------------- #
# 2. skip 记录：字段与统计
# --------------------------------------------------------------------------- #

def test_skip_record_has_tid_reasons_at(skip_log):
    rec = hive.record_machine_skip("T-0701", ["gpu>=24 不满足"], agent="win10")
    assert rec is not None
    assert set(rec) >= {"tid", "reasons", "at"}
    assert rec["tid"] == "T-0701" and rec["reasons"] == ["gpu>=24 不满足"]
    assert rec["at"]
    lines = [json.loads(x) for x in skip_log.read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["tid"] == "T-0701"


def test_skip_log_is_jsonl_and_appends(skip_log):
    hive.record_machine_skip("T-1", ["a"], agent="x")
    hive.record_machine_skip("T-2", ["b"], agent="x")
    assert len(hive.read_machine_skips()) == 2
    assert [r["tid"] for r in hive.read_machine_skips()] == ["T-1", "T-2"]


def test_read_machine_skips_survives_broken_lines(skip_log):
    """统计通道不能被一行残破 JSON 搞崩。"""
    skip_log.write_text('{"tid":"T-1","reasons":[],"at":"x"}\nnot json\n\n',
                        encoding="utf-8")
    assert [r["tid"] for r in hive.read_machine_skips()] == ["T-1"]


def test_stats_reports_machine_skip_counts(world, skip_log):
    """`hive stats` 的 machine_skip 计数：让「卡一直没人领」有归因。"""
    world.add_task("T-0001")
    hive.record_machine_skip("T-0701", ["gpu>=24 不满足"], agent="win10")
    stats = json.loads(world.hive("stats", "--json").stdout)
    assert stats["summary"]["machine_skip_today"] == 1
    assert stats["summary"]["machine_skip_total"] == 1
    assert stats["summary"]["machine_skip_tasks"] == ["T-0701"]
    out = world.hive("stats").stdout
    assert "机器预检跳过" in out


# --------------------------------------------------------------------------- #
# 3. 端到端：不满足 → 远端无 claim、本地无 worktree、skip 带 reasons
# --------------------------------------------------------------------------- #

def _remote_refs(world, kind: str) -> list[str]:
    """协调仓（裸仓）里某类分支 —— 这才是「远端有没有副作用」的判据。"""
    return world.refs(f"refs/heads/{kind}/*")


def _assign(world, tid: str, agent: str) -> None:
    """把卡派给 agent（写收件箱信号）。

    `work --once` 的 `pending()` 读的是 `inbox/<agent>/`（派单信号），不是
    「所有 ready 的卡」—— 所以 e2e 用例必须先 assign，否则 worker 根本没看到
    这张卡，测出来的「没有副作用」是假绿。
    """
    world.hive("assign", tid, "--agent", agent)


def _snapshot_card(world, tid: str) -> dict:
    card = world.card(tid)
    return {"state": card.get("state"), "owner": card.get("owner"),
            "retries": int(card.get("retries") or 0),
            "dispatch_miss": int(card.get("dispatch_miss") or 0)}


def test_worker_skips_card_when_machine_unfit(world, fake_cmd, skip_log, tmp_path):
    """核心用例：无 GPU 机器上跑 `work --once`，gpu>=24 的卡必须**原地不动**。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0701", repo="hive", paths=["src/a.py"],
                   verify=["true"])
    # 给这张卡补上机器硬条件（`task new` 没有 --machine 以外更细的口子，
    # 直接改卡面再推，模拟出题人写的卡）
    p = world.hive1 / "tasks" / "T-0701.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0701", ["tasks/T-0701.md"])

    # 这台机器声明 9GB 显存（不够）
    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "9"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=9", ["agents/win.json"])

    _assign(world, "T-0701", "win")        # 派单信号：worker 才看得到这张卡
    before_card = _snapshot_card(world, "T-0701")
    before_claim = _remote_refs(world, "claim")
    before_res = _remote_refs(world, "res")
    before_status = _remote_refs(world, "status")
    before_code = world.code_refs()

    p_run = world.run_worker("win", state=tmp_path / "state-win")
    assert p_run.returncode == 0, p_run.stdout + p_run.stderr

    # —— 远端零副作用 ——
    assert _remote_refs(world, "claim") == before_claim == []
    assert _remote_refs(world, "res") == before_res == []
    assert _remote_refs(world, "status") == before_status == []
    assert world.code_refs() == before_code, "预检失败却碰了代码仓（fetch/分支）"

    # —— 本地零副作用：没有 worktree ——
    wt_root = Path(tmp_path) / "state-win" / "wt"
    assert not (wt_root / "T-0701").exists(), "预检失败却建了 worktree"

    # —— skip 记录带具体 reasons ——
    skips = hive.read_machine_skips()
    assert skips, "预检跳过必须留一条 skip 记录"
    rec = [s for s in skips if s["tid"] == "T-0701"][-1]
    assert rec["reasons"] and any("gpu>=24" in r for r in rec["reasons"]), rec
    assert rec["agent"] == "win" and rec["at"]

    # —— 红线：机器不合格 ≠ 卡有问题 ——
    # 卡面必须与「worker 跑之前」一模一样：state/owner/retries/dispatch_miss
    # 一个都不许被机器预检改动（那正是「机器不合格≠卡有问题」的可测形式）。
    assert _snapshot_card(world, "T-0701") == before_card
    assert before_card["state"] not in ("blocked", "failed", "shelved")
    assert before_card["state"] != "done"

    # 日志里也要说人话（不是一句「没有待办任务」就完了）
    assert "机器条件不满足" in (p_run.stdout + p_run.stderr)


def test_worker_claims_normally_when_machine_fits(world, fake_cmd, skip_log,
                                                  tmp_path):
    """满足条件 → 正常领取并跑完（claim 分支出现、结果 done）。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0702", repo="hive", paths=["src/a.py"], verify=["true"])
    p = world.hive1 / "tasks" / "T-0702.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0702", ["tasks/T-0702.md"])

    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "48"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=48", ["agents/win.json"])

    _assign(world, "T-0702", "win")
    p_run = world.run_worker("win", state=tmp_path / "state-win")
    assert p_run.returncode == 0, p_run.stdout + p_run.stderr
    assert hive.read_machine_skips() == [], "合格的机器不该留 skip 记录"
    # 结果确实产出了（claim 分支在跑完后被释放，用 res 分支断言更稳）
    assert _remote_refs(world, "res"), "合格的机器应当正常领取并产出结果"


def test_preflight_off_falls_back_to_old_behaviour(world, fake_cmd, skip_log,
                                                   tmp_path):
    """`HIVE_MACHINE_PREFLIGHT=0` → 回退到旧行为：worker 照领（只剩总控过滤）。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0703", repo="hive", paths=["src/a.py"], verify=["true"])
    p = world.hive1 / "tasks" / "T-0703.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0703", ["tasks/T-0703.md"])

    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "9"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=9", ["agents/win.json"])

    _assign(world, "T-0703", "win")
    p_run = world.run_worker("win", state=tmp_path / "state-win",
                             env={**os.environ, hive.MACHINE_PREFLIGHT_ENV: "0"})
    assert p_run.returncode == 0, p_run.stdout + p_run.stderr
    assert hive.read_machine_skips() == [], "关掉预检后不该再写 skip 记录"
    assert _remote_refs(world, "res"), "关掉预检必须回退到旧行为（照常领取）"


# --------------------------------------------------------------------------- #
# 4. Worker.claim 自己也要拦（`hive claim` / `take` / MCP 走的是这条路）
# --------------------------------------------------------------------------- #

def test_worker_claim_refuses_unfit_machine(world, fake_cmd, skip_log, tmp_path):
    """直接调 `Worker.claim` 也拦得住：预检不能只挂在主循环上。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0704", repo="hive", paths=["src/a.py"])
    p = world.hive1 / "tasks" / "T-0704.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0704", ["tasks/T-0704.md"])
    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "9"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=9", ["agents/win.json"])

    w = hive.Worker(str(world.hive1), "win",
                    hive_state=str(tmp_path / "state-win"))
    assert w.claim("T-0704") is False
    assert _remote_refs(world, "claim") == [], "拒绝领取时不许 push claim 分支"
    err = getattr(w, "last_claim_error", None)
    assert err is not None and getattr(err, "kind", "") == "machine", err
    assert "机器条件" in str(err)
    assert hive.read_machine_skips(), "Worker.claim 拒绝时同样要留 skip 记录"


def test_cli_claim_refuses_unfit_machine(world, fake_cmd, skip_log):
    """CLI `hive claim` 也要拦，且退出码非 0、远端无 claim 分支。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0705", repo="hive", paths=["src/a.py"])
    p = world.hive1 / "tasks" / "T-0705.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0705", ["tasks/T-0705.md"])
    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "9"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=9", ["agents/win.json"])

    p_run = world.hive("claim", "T-0705", "--agent", "win", check=False)
    assert p_run.returncode != 0
    assert _remote_refs(world, "claim") == []
    assert world.card("T-0705")["state"] == "ready"


# --------------------------------------------------------------------------- #
# 5. 总控硬过滤：pending_matcher 的 machine 维度 + dispatch
# --------------------------------------------------------------------------- #

def test_pending_matcher_machine_dimension_is_hard_filter():
    """不满足的 agent **直接不进候选集**（不是降权），reasons 点名缺哪个键。"""
    card = _machine_card(machine=("gpu>=24",))
    unfit = _machine_agent(name="win10", machine={"gpu": "9"})
    fit = _machine_agent(name="fb98", machine={"gpu": "48"})

    verdict = pm.explain_match(card, unfit, cards={card["id"]: card},
                              machine=lambda c, a: hive.machine_preflight(c, a))
    assert verdict["matched"] is False
    assert any("机器条件" in r and "gpu>=24" in r for r in verdict["reasons"]), verdict
    assert verdict["score"] == 0, "未匹配的卡统一 0 分"

    assert pm.match_tasks_for_agent(
        {card["id"]: card}, unfit,
        machine=lambda c, a: hive.machine_preflight(c, a)) == []
    out = pm.match_tasks_for_agent(
        {card["id"]: card}, fit,
        machine=lambda c, a: hive.machine_preflight(c, a))
    assert [r["task"]["id"] for r in out] == ["T-0701"]


def test_pending_matcher_without_machine_behaves_exactly_as_before():
    """不给 machine 维度：输出与加这一维之前**逐字一致**（红线）。"""
    card = _machine_card(machine=("gpu>=24",))
    agent = _machine_agent(machine={"gpu": "9"})       # 声明不够，但没人问它
    assert pm.explain_match(card, agent, cards={})["matched"] is True
    assert pm.match_tasks_for_agent({card["id"]: card}, agent)


def test_pending_matcher_tolerates_machine_forms():
    """`machine` 可以是 dict / 二元组 / 抛异常的 callable —— 都不许炸。"""
    card = _machine_card()
    agent = _machine_agent()
    assert pm.machine_verdict(card, agent, None) == (True, [])
    assert pm.machine_verdict(card, agent, {"ok": False, "reasons": ["x"]}) == (False, ["x"])
    assert pm.machine_verdict(card, agent, lambda c, a: (False, ["y"])) == (False, ["y"])
    ok, why = pm.machine_verdict(card, agent,
                                 lambda c, a: (_ for _ in ()).throw(RuntimeError("boom")))
    assert ok is True and "boom" in why[0], "预检自身异常按放行处理，但要留痕"


def test_dispatch_hard_filters_by_machine(world, fake_cmd):
    """`hive dispatch` 先做机器硬过滤：不满足的 agent 不进候选集，原因点名。"""
    world.add_agent("win", "exec", caps=["windows"], command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0706", repo="hive", paths=["src/a.py"],
                   needs=["windows"])
    p = world.hive1 / "tasks" / "T-0706.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0706", ["tasks/T-0706.md"])
    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "9"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=9", ["agents/win.json"])

    out = world.hive_json("dispatch")
    assert out["plan"] == [], out
    reasons = {s["task"]: s["reason"] for s in out["skipped"]}
    assert "机器条件不满足" in reasons["T-0706"], out
    assert "gpu>=24" in reasons["T-0706"], out
    # 卡没被动过
    assert world.card("T-0706")["state"] == "ready"


def test_dispatch_still_plans_when_machine_fits(world, fake_cmd):
    world.add_agent("win", "exec", caps=["windows"], command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0707", repo="hive", paths=["src/a.py"], needs=["windows"])
    p = world.hive1 / "tasks" / "T-0707.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0707", ["tasks/T-0707.md"])
    cfg_p = world.hive1 / "agents" / "win.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = {"gpu": "48"}
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "agent: win declares gpu=48", ["agents/win.json"])

    out = world.hive_json("dispatch")
    assert {p_["task"]: p_["agent"] for p_ in out["plan"]} == {"T-0707": "win"}, out


# --------------------------------------------------------------------------- #
# 6. store 通道锁上二次复核：409 + 租约未写入
# --------------------------------------------------------------------------- #

def _card_row(tid="T-0708", machine=("gpu>=24",)) -> dict:
    row = {"id": tid, "title": "t", "state": "ready", "owner": "", "repo": "hive",
           "lease_minutes": 10, "updated": "2026-12-02T00:00:00+08:00"}
    if machine:
        row["machine_requirements"] = list(machine)
    return row


def _store(tmp_path, agents=None, checker=None) -> Store:
    """store 夹具：显式给 agents 表，复核器就不必去读磁盘。"""
    path = tmp_path / "store.db"
    if checker is not None:
        return Store(path, "n", machine_checker=checker)
    return Store(path, "n", agents=agents or {})


def test_store_claim_rejects_mismatched_machine_without_writing_lease(tmp_path):
    """409 分支：机器不符 → `E_MACHINE_MISMATCH`，**租约一个字节都不写**。"""
    s = _store(tmp_path, agents={"win10": {"name": "win10", "machine": {"gpu": "9"}}})
    s.ingest_cards({"T-0708": _card_row()})
    seq_before = s.last_seq()

    with pytest.raises(StoreError) as ei:
        s.claim("T-0708", "win10", term=1, lease_minutes=10)
    assert ei.value.code == "E_MACHINE_MISMATCH", ei.value
    assert ei.value.reasons and any("gpu>=24" in r for r in ei.value.reasons)

    # 租约没写、卡面状态没动、op 日志没长
    assert s.claim_info("T-0708") is None, "机器不符时不许写租约"
    assert s.task("T-0708")["state"] == "ready"
    assert s.task("T-0708")["owner"] == ""
    assert s.last_seq() == seq_before, "机器不符时不许落 op"


def test_store_claim_accepts_matching_machine(tmp_path):
    s = _store(tmp_path, agents={"win10": {"name": "win10", "machine": {"gpu": "48"}}})
    s.ingest_cards({"T-0708": _card_row()})
    out = s.claim("T-0708", "win10", term=1, lease_minutes=10)
    assert out["ok"] and out["claim"]["owner"] == "win10"
    assert s.claim_info("T-0708") is not None


def test_store_claim_without_machine_requirements_is_unchanged(tmp_path):
    """没有机器条件的卡：store 领取行为与今天完全一致（红线）。"""
    s = _store(tmp_path, agents={"win10": {"name": "win10", "machine": {"gpu": "9"}}})
    s.ingest_cards({"T-0709": _card_row("T-0709", machine=())})
    assert s.claim("T-0709", "win10", term=1, lease_minutes=10)["ok"] is True


def test_store_claim_unknown_agent_passes_with_warning(tmp_path, capsys):
    """查不到 agent 声明（旧 worker / 未登记）：兼容优先，放行 + 留 warn。"""
    s = _store(tmp_path, agents={})
    s.ingest_cards({"T-0710": _card_row("T-0710")})
    assert s.claim("T-0710", "ghost", term=1, lease_minutes=10)["ok"] is True
    err = capsys.readouterr().err
    assert "未复核" in err or "查不到" in err, err


def test_store_claim_ignores_broken_checker(tmp_path):
    """复核器自己抛异常：按放行处理，绝不能把队列判死。"""
    def boom(card, agent, digest=""):
        raise RuntimeError("checker broken")
    s = _store(tmp_path, checker=boom)
    s.ingest_cards({"T-0711": _card_row("T-0711")})
    assert s.claim("T-0711", "win10", term=1, lease_minutes=10)["ok"] is True


def test_store_machine_digest_mismatch_is_reported(tmp_path, capsys):
    """digest 与配置不符：留 warn，但以**配置**为准继续判。"""
    s = _store(tmp_path, agents={"win10": {"name": "win10", "machine": {"gpu": "9"}}})
    s.ingest_cards({"T-0712": _card_row("T-0712")})
    with pytest.raises(StoreError):
        s.claim("T-0712", "win10", term=1, lease_minutes=10,
                machine_digest="deadbeefdeadbeef")
    assert "machine_digest" in capsys.readouterr().err


def test_store_no_checker_means_no_judgement(tmp_path):
    """显式 `machine_checker` 传 None 的语义变了（默认会装复核器）——

    这里钉的是「显式关掉」的入口：传一个恒放行的复核器。
    """
    s = _store(tmp_path, checker=lambda card, agent, digest="": (True, []))
    s.ingest_cards({"T-0713": _card_row("T-0713")})
    assert s.claim("T-0713", "win10", term=1, lease_minutes=10)["ok"] is True


def test_store_default_checker_reads_agents_from_hive_dir(tmp_path):
    """默认复核器能从协调仓目录读到 `agents/<name>.json`（集群不用改一行）。"""
    hive_dir = tmp_path / "coord"
    (hive_dir / "agents").mkdir(parents=True)
    (hive_dir / "agents" / "win10.json").write_text(
        json.dumps({"name": "win10", "machine": {"gpu": "9"}}, ensure_ascii=False),
        encoding="utf-8")
    s = Store(tmp_path / "s.db", "n", hive_dir=hive_dir)
    s.ingest_cards({"T-0714": _card_row("T-0714")})
    with pytest.raises(StoreError) as ei:
        s.claim("T-0714", "win10", term=1, lease_minutes=10)
    assert ei.value.code == "E_MACHINE_MISMATCH"


def test_store_claim_error_classified_as_machine_not_taken():
    """store 的 409 必须归成 `machine`，不能被当成「被别人抢走」。"""
    kind = hive._classify_store_error("E_MACHINE_MISMATCH",
                                      "T-1 的机器条件与 win10 不符：gpu>=24", 409)
    assert kind == "machine"
    err = hive.StoreCallError("x", kind="machine", code="E_MACHINE_MISMATCH",
                              reasons=["gpu>=24 不满足：本机声明 gpu=9"])
    text = err.describe("T-1")
    assert "机器硬条件" in text and "不是被别人抢走" in text
    assert "gpu>=24" in text


# --------------------------------------------------------------------------- #
# 7. 可观测：task list / status / agent show
# --------------------------------------------------------------------------- #

def _push_machine_task(world, tid: str, machine=("gpu>=24",), **kw):
    world.add_task(tid, repo="hive", paths=["src/a.py"], **kw)
    p = world.hive1 / "tasks" / f"{tid}.md"
    text = p.read_text(encoding="utf-8")
    body = "\n".join(f"  - {m}" for m in machine)
    text = text.replace("\n---\n",
                        f"\nmachine_requirements:\n{body}\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        f"task: machine_requirements on {tid}", [f"tasks/{tid}.md"])


def _push_agent_machine(world, name: str, machine: dict, **kw):
    cfg_p = world.hive1 / "agents" / f"{name}.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["machine"] = machine
    cfg.update(kw)
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        f"agent: {name} machine", [f"agents/{name}.json"])


def test_task_list_json_exposes_machine_ok(world, fake_cmd):
    """`task list --json` 每张卡带 machine_ok / machine_reasons（对当前 agent）。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    _push_machine_task(world, "T-0715")
    _push_agent_machine(world, "win", {"gpu": "9"})

    rows = {r["id"]: r for r in world.hive_json("task", "list", "--agent", "win")}
    row = rows["T-0715"]
    assert row["machine_ok"] is False
    assert row["machine_reasons"] and "gpu>=24" in row["machine_reasons"][0]

    # 合格机器：true + 空 reasons
    _push_agent_machine(world, "win", {"gpu": "48"})
    rows = {r["id"]: r for r in world.hive_json("task", "list", "--agent", "win")}
    assert rows["T-0715"]["machine_ok"] is True
    assert rows["T-0715"]["machine_reasons"] == []


def test_task_list_without_agent_keeps_null_machine_ok(world):
    """不给 --agent 时 machine_ok 是 null（「不适用」），不伪造成 True。"""
    _push_machine_task(world, "T-0716")
    rows = {r["id"]: r for r in world.hive_json("task", "list")}
    assert rows["T-0716"]["machine_ok"] is None
    assert rows["T-0716"]["machine_reasons"] == []


def test_status_json_exposes_machine_ok(world, fake_cmd):
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    _push_machine_task(world, "T-0717")
    _push_agent_machine(world, "win", {"gpu": "9"})
    rows = world.hive_json("status", "--agent", "win")
    row = [r for r in rows if r["id"] == "T-0717"][0]
    assert row["machine_ok"] is False
    assert row["machine_reasons"] and "gpu>=24" in row["machine_reasons"][0]


def test_agent_show_lists_unclaimable_cards(world, fake_cmd):
    """`hive agent show <name>` 输出「本机不可领的卡」清单（机器声明写错的入口）。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    _push_machine_task(world, "T-0718")
    _push_agent_machine(world, "win", {"gpu": "9"})

    out = world.hive("agent", "show", "--name", "win").stdout
    assert "本机不可领的卡" in out
    assert "T-0718" in out and "gpu>=24" in out

    payload = world.hive_json("agent", "show", "--name", "win")
    assert payload["machine_digest"]
    blocked = payload["machine_blocked"]
    assert [r["id"] for r in blocked] == ["T-0718"]
    assert blocked[0]["machine_ok"] is False


def test_agent_show_reports_no_blocked_cards(world, fake_cmd):
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    _push_machine_task(world, "T-0719")
    _push_agent_machine(world, "win", {"gpu": "48"})
    out = world.hive("agent", "show", "--name", "win").stdout
    assert "本机不可领的卡：（无" in out


# --------------------------------------------------------------------------- #
# 8. 红线汇总：全程不改卡的状态
# --------------------------------------------------------------------------- #

def test_machine_mismatch_never_marks_card_broken(world, fake_cmd, skip_log,
                                                  tmp_path):
    """反复跳过也不许把卡标 blocked/failed/shelved —— 它只是对这台机器不可领。"""
    world.add_agent("win", "exec", command=fake_cmd,
                    repos={"hive": world.code_clone("win")})
    world.add_task("T-0720", repo="hive", paths=["src/a.py"])
    p = world.hive1 / "tasks" / "T-0720.md"
    text = p.read_text(encoding="utf-8")
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>=24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: machine_requirements on T-0720", ["tasks/T-0720.md"])
    _push_agent_machine(world, "win", {"gpu": "9"})
    _assign(world, "T-0720", "win")

    before = _snapshot_card(world, "T-0720")
    for i in range(3):
        world.run_worker("win", state=tmp_path / "state-win")
        after = _snapshot_card(world, "T-0720")
        assert after == before, f"第 {i + 1} 轮之后卡面被机器预检改动了：{after}"
        assert after["state"] not in ("blocked", "failed", "shelved", "done")

    # dispatch_miss / retries 也不该被这件事推高（那是「派了没人接」的计数）
    assert before["dispatch_miss"] == 0
    assert before["retries"] == 0
    # 三轮都留了 skip 记录
    assert len([s for s in hive.read_machine_skips() if s["tid"] == "T-0720"]) == 3


def test_skip_log_path_honours_env(tmp_path, monkeypatch):
    monkeypatch.setenv(hive.SKIP_LOG_ENV, str(tmp_path / "custom.jsonl"))
    assert hive.machine_skip_log_path() == tmp_path / "custom.jsonl"
    monkeypatch.delenv(hive.SKIP_LOG_ENV)
    assert hive.machine_skip_log_path().name == hive.SKIP_LOG_NAME

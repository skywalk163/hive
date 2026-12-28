"""T-1378 Discovery 签字门禁：FDE 卡未签字时 take/accept/claim/dispatch/work 拦截。

门禁口径（与 hive_fde.py 唯一真源一致）：
- 触发对象：FDE 卡 = 卡面任一 FDE 字段非空；老卡（无 FDE 字段）零影响。
- 放行条件：discovery_ref 非空 且 discovery_status == signed。
- 未放行（unreferenced / pending / expired / 引用为空）一律阻塞，固定原因
  「等待 Discovery 签字」，不产生任何副作用。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive  # noqa: E402
import hive_fde  # noqa: E402

REASON = "等待 Discovery 签字"


def _agent(world, name="a1", mode="manual"):
    world.add_agent(name, mode,
                    repos={"hive": world.code_clone(name)},
                    worktrees=str(world.root / f"wt-{name}"))
    return world.root / f"wt-{name}"


def _wt_env(wt_root: Path) -> dict:
    """把 worktree 根钉在夹具目录（pytest 的 cwd 可能就在某棵 task worktree 里）。"""
    return {"HIVE_WORKTREES": str(wt_root)}


def _new_fde(world, tid, *extra, repo="hive"):
    world.hive("task", "new", "--id", tid, "--title", f"FDE {tid}",
               "--repo", repo, "--body", "x", *extra)


def _no_claim_refs(world, tid):
    refs = world.refs("refs/heads/claim/*")
    assert not any(r.endswith(f"/{tid}") for r in refs), refs


UNSIGNED_VARIANTS = [
    ("--discovery-ref", "discovery/x.md", "--discovery-status", "pending"),
    ("--discovery-ref", "discovery/x.md", "--discovery-status", "expired"),
    ("--discovery-ref", "discovery/x.md", "--discovery-status", "unreferenced"),
    ("--business-outcome", "只有结果、没有引用 Discovery"),
]


# --------------------------------------------------------------------------- #
# take / claim / accept：拒绝且零副作用
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("extra", UNSIGNED_VARIANTS)
def test_take_rejects_unsigned_fde_without_side_effects(world, extra):
    wt_root = _agent(world)
    _new_fde(world, "T-0101", *extra)
    r = world.hive("take", "T-0101", "--agent", "a1", check=False)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "T-0101" in out and REASON in out, out
    assert not (wt_root / "T-0101").exists()
    _no_claim_refs(world, "T-0101")
    assert world.refs("refs/heads/res/*") == []
    card = world.card("T-0101")
    assert card["state"] == "ready"
    assert not card.get("owner")


@pytest.mark.parametrize("extra", UNSIGNED_VARIANTS)
def test_claim_rejects_unsigned_fde(world, extra):
    _agent(world)
    _new_fde(world, "T-0102", *extra)
    r = world.hive("claim", "T-0102", "--agent", "a1", check=False)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "T-0102" in out and REASON in out, out
    _no_claim_refs(world, "T-0102")


def test_accept_rejects_unsigned_fde(world):
    wt_root = _agent(world, "a1", mode="accept")
    _new_fde(world, "T-0103", "--discovery-ref", "discovery/x.md",
             "--discovery-status", "pending")
    world.hive("assign", "T-0103", "--agent", "a1")
    r = world.hive("accept", "T-0103", "--agent", "a1", check=False,
                   env=_wt_env(wt_root))
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "T-0103" in out and REASON in out, out
    _no_claim_refs(world, "T-0103")
    assert not (wt_root / "T-0103").exists()
    card = world.card("T-0103")
    assert not card.get("accepted_at"), card
    assert world.refs("refs/heads/res/*") == []


# --------------------------------------------------------------------------- #
# 放行：signed + ref 非空；老卡行为不变
# --------------------------------------------------------------------------- #
def test_signed_fde_card_can_be_taken(world):
    wt_root = _agent(world)
    _new_fde(world, "T-0110",
             "--discovery-ref", "discovery/internal-light.md#signed",
             "--discovery-status", "signed",
             "--business-outcome", "每周少做 3 次手工核对",
             "--demo-ref", "https://example.com/demo")
    r = world.hive("take", "T-0110", "--agent", "a1", check=False,
                   env=_wt_env(wt_root))
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert (wt_root / "T-0110").exists()
    assert any(x.endswith("claim/T-0110") for x in world.refs("refs/heads/claim/*"))


def test_old_card_without_fde_fields_still_claimable(world):
    wt_root = _agent(world)
    world.hive("task", "new", "--id", "T-0111", "--title", "老卡",
               "--repo", "hive", "--body", "x")
    r = world.hive("take", "T-0111", "--agent", "a1", check=False,
                   env=_wt_env(wt_root))
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert (wt_root / "T-0111").exists()


# --------------------------------------------------------------------------- #
# dispatch：跳过阻塞卡，放行已签字卡与老卡
# --------------------------------------------------------------------------- #
def test_dispatch_skips_blocked_fde_and_keeps_signed_and_old(world):
    world.add_agent("a1", "exec", repos={"hive": world.code_clone("a1")})
    world.add_agent("a2", "exec", repos={"hive": world.code_clone("a2")})
    _new_fde(world, "T-0120", "--discovery-ref", "discovery/x.md",
             "--discovery-status", "pending")
    _new_fde(world, "T-0121",
             "--discovery-ref", "discovery/internal-light.md",
             "--discovery-status", "signed",
             "--business-outcome", "可用", "--demo-ref", "demo.md")
    world.hive("task", "new", "--id", "T-0122", "--title", "老卡",
               "--repo", "hive", "--body", "x")

    data = json.loads(world.hive("dispatch", "--json",
                                 env={"HIVE_MAX_PER_REPO": "2"}).stdout)
    planned = {p["task"] for p in data["plan"]}
    assert "T-0121" in planned and "T-0122" in planned, data
    assert "T-0120" not in planned, data
    skipped = {s["task"]: s["reason"] for s in data["skipped"]}
    assert "T-0120" in skipped and REASON in skipped["T-0120"], skipped
    # 阻塞卡不被派发、不占 owner、不失败
    assert world.card("T-0120")["state"] == "ready"
    assert not world.card("T-0120").get("owner")


# --------------------------------------------------------------------------- #
# worker 选择逻辑（work 主循环）：pending / preflight_pending 跳过阻塞卡
# --------------------------------------------------------------------------- #
def test_worker_pending_and_preflight_skip_blocked_fde(world):
    _agent(world)
    _new_fde(world, "T-0130", "--discovery-ref", "discovery/x.md",
             "--discovery-status", "pending")
    _new_fde(world, "T-0131",
             "--discovery-ref", "discovery/internal-light.md",
             "--discovery-status", "signed",
             "--business-outcome", "可用", "--demo-ref", "demo.md")
    world.hive("task", "new", "--id", "T-0132", "--title", "老卡",
               "--repo", "hive", "--body", "x")

    w = hive.Worker(world.hive1, "a1")

    cards = [("T-0130", world.card("T-0130")),
             ("T-0131", world.card("T-0131")),
             ("T-0132", world.card("T-0132"))]
    kept = [tid for tid, _ in w.preflight_pending(cards)]
    assert "T-0130" not in kept, kept
    assert "T-0131" in kept and "T-0132" in kept, kept

    inbox = world.hive1 / "inbox" / "a1"
    inbox.mkdir(parents=True, exist_ok=True)
    for tid in ("T-0130", "T-0131", "T-0132"):
        (inbox / f"{tid}.md").write_text("x", encoding="utf-8")
    pending = [tid for tid, _ in w.pending()]
    assert "T-0130" not in pending, pending
    assert "T-0131" in pending and "T-0132" in pending, pending

    # 阻塞卡全程不改状态
    assert world.card("T-0130")["state"] == "ready"


def test_hive_fde_gate_rule_consistency():
    """门禁判据唯一口径：与 hive_fde 完全一致。"""
    assert hive_fde.fde_block_reason({"business_outcome": "x"}) == REASON
    assert hive_fde.fde_block_reason(
        {"discovery_ref": "discovery/a.md", "discovery_status": "signed"}) == ""
    assert hive_fde.fde_block_reason({"id": "T-old"}) == ""
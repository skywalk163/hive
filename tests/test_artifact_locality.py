"""T-0602：本机产物归属（`artifacts_on`）、`--local-artifacts` 与误领零成本退出。

四组断言，全部不需要真集群 / 真代码仓：

1. **归属判定** —— 非属主机跳过、属主机可领（claim 前预检层，T-0601 的硬口径）；
2. **出题三字段** —— `--local-artifacts` 一次折出 storage/artifacts_on/manual，
   `--no-manual` 能覆盖，且 `manual` 能写进卡面再读回来；
3. **误领退出** —— `bounce` 后卡回 ready、租约清空，**没有 fetch / sync_main /
   删结果物 / 动 worktree**（用假仓库记录调用）；
4. **force 二次确认** —— 风险文案是纯函数、必须同时给足 force + yes。

看板侧只断言 `dashboard/serve.py` 把 `artifacts_on` 摊平进 `/api/status`
（橙色标记的绘制在 dashboard/app.js，不在本卡允许路径内，见 docs/机器条件与产物归属.md）。
"""
from __future__ import annotations

import contextlib
import json
import sys
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard"))

import hive  # noqa: E402
import hive_machine  # noqa: E402

DOCS = ROOT / "docs" / "机器条件与产物归属.md"


# --------------------------------------------------------------------------- #
# 1. 归属判定：只有 artifacts_on 指定的 agent 能领
# --------------------------------------------------------------------------- #

def _card(**extra):
    card = {
        "id": "T-9001", "title": "本机产物卡", "repo": "hive", "state": "ready",
        "machine_requirements": ["storage=local_only", "artifacts_on=fb98-dsh"],
    }
    card.update(extra)
    return card


def test_artifacts_on_only_owner_can_claim(monkeypatch):
    """同 OS / 同 GPU 也照样拦：artifacts_on 是硬条件，不是优先级。"""
    monkeypatch.delenv(hive.MACHINE_PREFLIGHT_ENV, raising=False)
    card = _card()

    other_ok, reasons = hive.machine_preflight(card, {"name": "doubao-win"})
    assert other_ok is False
    assert reasons and "artifacts_on=fb98-dsh" in reasons[0]
    assert "结果物只在那台机器上" in reasons[0]

    owner_ok, owner_reasons = hive.machine_preflight(card, {"name": "fb98-dsh"})
    assert owner_ok is True and owner_reasons == []


def test_storage_local_only_without_artifacts_on_is_also_hard():
    """只有 storage=local_only 时，未声明本机存储口径的机器同样领不走。"""
    card = {"id": "T-9002", "machine_requirements": ["storage=local_only"]}
    ok, reasons = hive.machine_preflight(card, {"name": "doubao-win"})
    assert ok is False and "storage=local_only" in reasons[0]
    ok2, _ = hive.machine_preflight(
        card, {"name": "doubao-win", "machine": {"storage": "local_only"}})
    assert ok2 is True


def test_cards_without_machine_requirements_are_untouched():
    """老卡零变化：没有 machine_requirements 时预检恒放行。"""
    assert hive.machine_preflight({"id": "T-9003"}, {"name": "any"}) == (True, [])


# --------------------------------------------------------------------------- #
# 2. `--local-artifacts` 的三个字段
# --------------------------------------------------------------------------- #

def test_local_artifacts_fields_are_exactly_three():
    fields = hive.local_artifacts_card_fields("fb98-dsh")
    assert fields == {
        "machine_requirements": ["storage=local_only", "artifacts_on=fb98-dsh"],
        "manual": True,
    }
    parsed = hive_machine.parse_requirements(fields["machine_requirements"])
    assert parsed == {"storage": "local_only", "artifacts_on": "fb98-dsh"}


def test_local_artifacts_no_manual_override():
    fields = hive.local_artifacts_card_fields("fb98-dsh", manual=False)
    assert fields["manual"] is False
    assert "storage=local_only" in fields["machine_requirements"]


def test_local_artifacts_requires_agent_name():
    with pytest.raises(hive.HiveError):
        hive.local_artifacts_card_fields("  ")


def test_manual_and_artifacts_on_roundtrip_through_card(tmp_path):
    """`manual` 必须在 TASK_FIELDS 里，否则 retry/take 重写卡面时会把它吞掉。"""
    assert "manual" in hive.TASK_FIELDS
    p = tmp_path / "T-9004.md"
    hive.write_card(p, {
        "id": "T-9004", "title": "本机产物", "repo": "hive", "state": "ready",
        "machine_requirements": ["storage=local_only", "artifacts_on=fb98-dsh"],
        "manual": True,
    }, "正文\n")
    data, _body = hive.parse_card(p)
    assert data["manual"] is True
    assert data["machine_requirements"] == ["storage=local_only", "artifacts_on=fb98-dsh"]
    assert hive.artifacts_on_of(data) == "fb98-dsh"


def test_prompt_warning_is_at_the_top():
    """`hive prompt` 顶部先喊「产物在别的机器」，且只在 artifacts_on 卡上出现。"""
    warn = hive.render_artifact_warning(_card())
    assert warn.startswith("⚠ **本卡结果物只存在于 fb98-dsh")
    assert "无法验收" in warn
    assert hive.render_artifact_warning({"id": "T-9005"}) == ""


# --------------------------------------------------------------------------- #
# 3. 误领零成本退出（bounce）
# --------------------------------------------------------------------------- #

def _fake_hive(tmp_path, card, claim, calls):
    h = hive.Hive.__new__(hive.Hive)
    h.dir = tmp_path
    h.fetch = lambda *a, **k: calls.append("fetch")
    h.sync_main = lambda *a, **k: calls.append("sync_main")
    h.card = lambda tid: card
    h.claim_info = lambda tid: claim
    h._bump_fence = lambda c, cl=None: c.__setitem__(
        "fence", max(int(c.get("fence") or 0), int((cl or {}).get("fence") or 0)) + 1)
    h.save_card = lambda data, body=None: calls.append(("save", dict(data), body))
    h.commit_and_push = lambda msg, paths=None: calls.append(("push", msg, paths))
    return h


def _patch_bounce_env(monkeypatch, calls):
    monkeypatch.setattr(hive, "rev_parse", lambda cwd, ref: None)   # 没有远端 claim 分支
    monkeypatch.setattr(hive, "git_net", lambda *a, **k: calls.append(("git_net", a)))
    monkeypatch.setattr(hive, "clear_local_lease", lambda tid: calls.append("clear_lease"))
    monkeypatch.setattr(hive, "claim_backend", lambda: "git")
    monkeypatch.setattr(hive, "cluster_release_lease",
                        lambda tid: calls.append("cluster_release"))
    monkeypatch.setattr(hive, "chat_artifact_bounce",
                        lambda *a, **k: calls.append("chat"))


def test_bounce_returns_ready_without_fetch_or_deleting_results(tmp_path, monkeypatch):
    calls = []
    card = _card(id="T-9006", state="assigned", owner="doubao-win",
                 fence=2, _body="正文\n", _path=tmp_path / "tasks" / "T-9006.md")
    h = _fake_hive(tmp_path, card,
                   {"agent": "doubao-win", "fence": 2,
                    "claimed_at": "2026-12-02T10:00:00+08:00"}, calls)
    _patch_bounce_env(monkeypatch, calls)

    out = h.cmd_bounce("T-9006", "这台机器没有训练产物，领错了；约 3 分钟",
                       agent="doubao-win")

    assert out["state"] == "ready" and out["owner"] is None
    assert out["worktree_kept"] is True and out["result_kept"] is True
    # 零成本：代码仓一次都不 sync/fetch（协调仓只推这张卡，由 commit_and_push 负责，
    # 这里是 fake，只记录调用形状；训练仓那几 GB 的同步绝不会发生）
    assert "sync_main" not in [c for c in calls if isinstance(c, str)]
    assert not [c for c in calls if isinstance(c, tuple) and c[0] == "git_net"]
    assert "clear_lease" in calls and "cluster_release" in calls and "chat" in calls

    saved = [c for c in calls if isinstance(c, tuple) and c[0] == "save"][-1]
    assert saved[1]["state"] == "ready" and saved[1]["owner"] is None
    assert saved[1]["fence"] == 3                      # 旧 worker 的结果一律作废
    assert "误领退出 bounce" in saved[2]
    assert "worktree" in saved[2] and "未删除" in saved[2]
    assert "约 3 分钟" in saved[2]


def test_bounce_requires_reason(tmp_path, monkeypatch):
    calls = []
    card = _card(id="T-9007", state="assigned", owner="doubao-win",
                 _body="", _path=tmp_path / "x.md")
    h = _fake_hive(tmp_path, card, {"agent": "doubao-win"}, calls)
    _patch_bounce_env(monkeypatch, calls)
    with pytest.raises(hive.HiveError, match="--reason"):
        h.cmd_bounce("T-9007", "", agent="doubao-win")


def test_bounce_only_owner_or_controller(tmp_path, monkeypatch):
    calls = []
    card = _card(id="T-9008", state="assigned", owner="fb98-dsh",
                 _body="", _path=tmp_path / "x.md")
    h = _fake_hive(tmp_path, card, {"agent": "fb98-dsh"}, calls)
    _patch_bounce_env(monkeypatch, calls)

    with pytest.raises(hive.HiveError, match="不是当前 owner"):
        h.cmd_bounce("T-9008", "领错了", agent="doubao-win")

    # 总控可以替别人退
    out = h.cmd_bounce("T-9008", "总控回收", agent="doubao-win", who="controller")
    assert out["state"] == "ready"


def test_bounce_refuses_terminal_cards(tmp_path, monkeypatch):
    calls = []
    card = _card(id="T-9009", state="done", owner="", _body="", _path=tmp_path / "x.md")
    h = _fake_hive(tmp_path, card, {}, calls)
    _patch_bounce_env(monkeypatch, calls)
    with pytest.raises(hive.HiveError, match="终态"):
        h.cmd_bounce("T-9009", "x", agent="doubao-win")


# --------------------------------------------------------------------------- #
# 4. force：二次确认 + 风险文案（函数级）
# --------------------------------------------------------------------------- #

def test_force_notice_names_both_machines_and_the_risk():
    notice = hive.artifact_force_notice(_card(id="T-9010"), "doubao-win")
    assert "T-9010" in notice
    assert "fb98-dsh" in notice          # 产物在哪
    assert "doubao-win" in notice        # 谁想领
    assert "无法验收" in notice
    assert "--yes" in notice             # 二次确认的入口


def test_force_requires_explicit_confirmation():
    card = _card(id="T-9011")
    assert hive.artifact_force_allowed(card, "doubao-win", force=False, yes=False) is False
    assert hive.artifact_force_allowed(card, "doubao-win", force=True, yes=False) is False
    assert hive.artifact_force_allowed(card, "doubao-win", force=True, yes=True) is True
    # 本来就在属主机上：不需要 force
    assert hive.artifact_force_allowed(card, "fb98-dsh", force=False, yes=False) is True


# --------------------------------------------------------------------------- #
# 5. 看板：/api/status 透出本机产物归属（前端绘制不在本卡路径内）
# --------------------------------------------------------------------------- #

@contextlib.contextmanager
def _board(status_path):
    import serve
    srv = serve.ThreadingHTTPServer(
        ("127.0.0.1", 0), serve.build_handler(str(status_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_api_status_exposes_artifacts_on(tmp_path):
    p = tmp_path / "status.json"
    p.write_text(json.dumps([
        {"id": "T-9012", "state": "ready",
         "machine": {"artifacts_on": "fb98-dsh", "storage": "local_only"},
         "machine_text": "仅 fb98-dsh"},
        {"id": "T-9013", "state": "ready", "machine": {}},
    ], ensure_ascii=False), encoding="utf-8")

    with _board(p) as base:
        with urllib.request.urlopen(base + "/api/status", timeout=10) as r:
            rows = json.loads(r.read().decode("utf-8"))

    by_id = {row["id"]: row for row in rows}
    assert by_id["T-9012"]["artifacts_on"] == "fb98-dsh"
    assert by_id["T-9012"]["local_artifacts"] is True
    # 普通卡一个字段都不加：旧快照的响应体逐字节不变
    assert "artifacts_on" not in by_id["T-9013"]
    assert "local_artifacts" not in by_id["T-9013"]


# --------------------------------------------------------------------------- #
# 6. 文档
# --------------------------------------------------------------------------- #

def test_docs_exist_and_cover_three_card_types():
    text = DOCS.read_text(encoding="utf-8")
    assert "artifacts_on" in text
    assert "storage=local_only" in text
    assert "bounce" in text
    assert "--local-artifacts" in text
    # 三种卡型对照 + 误领 SOP
    assert "普通卡" in text and "平台专用卡" in text and "本机产物卡" in text
    assert "误领" in text

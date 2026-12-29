"""T-1492 判据：外部签署凭证吊销 attest revoke + verify/fde_check 识别已吊销。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "scripts" / "fde_check.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DOC = """# Discovery：HMAC 凭证组

> 当前状态：待访谈
> 关联任务组：demo-group
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周手工拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏看板演示 | 1 周 |
| 成功标准 | 每周少做 3 次手工核对 | 可感知 |
| 业务负责人签字 | （待签） | 与机读行一致 |
| 当前状态 | 待访谈 | 与机读行一致 |
| 关联任务组 | demo-group | 与卡面一致 |
"""

GROUP = "demo-group"
KEY_REL = "proofs/test.key"
KEY_BYTES = b"test-hmac-key-not-secret\n"


def _prep(world, group=GROUP):
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{group}.md").write_bytes(DOC.replace("demo-group", group).encode("utf-8"))
    world.hive("discovery", "sign", group, "--by", "张三", "--role", "业务负责人")


def _key(world, rel=KEY_REL, data=KEY_BYTES):
    p = world.hive1 / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _sign(world, group=GROUP):
    return world.hive(
        "discovery", "attest", "sign", group, "--signer", "李四",
        "--role", "法务", "--key-file", KEY_REL,
        "--at", "2026-12-29T09:00:00+08:00", "--note", "本地 HMAC 测试")


def test_sign_verify_then_revoke_then_verify_revoked(world):
    _prep(world)
    _key(world)
    assert _sign(world).returncode == 0

    # sign 后 verify ok（未吊销不输出 revoked 字段，行为不变）
    v0 = world.hive("discovery", "attest", "verify", GROUP, "--key-file", KEY_REL,
                    "--json")
    assert v0.returncode == 0, v0.stdout + v0.stderr
    d0 = json.loads(v0.stdout)
    assert d0["ok"] is True and d0["mac_ok"] is True
    assert "revoked" not in d0

    # revoke（--json）：原凭证保留，追加吊销字段
    rv = world.hive("discovery", "attest", "revoke", GROUP,
                    "--reason", "签署人离职，凭证作废", "--by", "王五", "--json")
    assert rv.returncode == 0, rv.stdout + rv.stderr
    rvd = json.loads(rv.stdout)
    assert rvd["revoked"] is True and rvd["already_revoked"] is False
    assert rvd["series"] == GROUP
    assert rvd["revoked_reason"] == "签署人离职，凭证作废"
    assert rvd["revoked_by"] == "王五"
    assert rvd["revoked_at"]

    att = json.loads((world.hive1 / "discovery" / f"{GROUP}.attest.json")
                     .read_text(encoding="utf-8"))
    assert len(att["attests"]) == 1
    item = att["attests"][0]
    assert item["revoked"] is True
    assert item["revoked_reason"] == "签署人离职，凭证作废"
    assert item["revoked_by"] == "王五"
    assert item["revoked_at"] == rvd["revoked_at"]
    # 原凭证未删除
    assert item["provider"] == "local-hmac" and item["signer"] == "李四"
    assert (world.hive1 / item["proof"]).is_file()

    # 再次吊销：幂等，不改写 revoked_at
    rv2 = world.hive("discovery", "attest", "revoke", GROUP,
                     "--reason", "重复吊销", "--by", "赵六", "--json")
    assert rv2.returncode == 0, rv2.stdout + rv2.stderr
    rv2d = json.loads(rv2.stdout)
    assert rv2d["revoked"] is True and rv2d["already_revoked"] is True
    assert rv2d["revoked_at"] == rvd["revoked_at"]
    assert rv2d["revoked_reason"] == "签署人离职，凭证作废"
    att2 = json.loads((world.hive1 / "discovery" / f"{GROUP}.attest.json")
                      .read_text(encoding="utf-8"))
    assert len(att2["attests"]) == 1
    assert att2["attests"][0]["revoked_at"] == rvd["revoked_at"]

    # revoke 后 verify：revoked:true / ok:false / exit 1，保留原字段
    v1 = world.hive("discovery", "attest", "verify", GROUP, "--key-file", KEY_REL,
                    "--json", check=False)
    assert v1.returncode == 1
    d1 = json.loads(v1.stdout)
    assert d1["revoked"] is True and d1["ok"] is False
    for key in ("series", "attest_count", "proof_ok", "doc_sha_ok",
                "mac_checked", "mac_ok"):
        assert key in d1
    assert d1["proof_ok"] is True and d1["mac_ok"] is True

    vt = world.hive("discovery", "attest", "verify", GROUP, "--key-file", KEY_REL,
                    check=False)
    assert vt.returncode == 1
    assert "未通过" in vt.stdout and "已吊销" in vt.stdout


def test_revoke_without_attest_record_errors(world):
    _prep(world)
    r = world.hive("discovery", "attest", "revoke", GROUP, "--reason", "x",
                   check=False)
    assert r.returncode != 0
    assert "attest.json" in (r.stdout + r.stderr) or "没有" in (r.stdout + r.stderr)


def _write_fde_fixture(root: Path):
    """在 world.hive1 里加计划与一张 signed FDE 卡，让 fde_check 可跑（不改真实签字/凭证）。"""
    (root / "plans").mkdir(exist_ok=True)
    (root / "plans" / f"{GROUP}-plan.md").write_bytes((
        "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
        "| 2026-12-30 | 首版 | 启动 | 基线 |\n").encode("utf-8"))
    (root / "tasks").mkdir(exist_ok=True)
    (root / "tasks" / "T-9001.md").write_bytes(("\n".join([
        "---", "id: T-9001", "title: 卡 T-9001", "repo: hive",
        "state: done",
        "discovery_ref: discovery/%s.md" % GROUP,
        "discovery_status: signed",
        "business_outcome: 每周少做 3 次手工核对",
        "demo_ref: docs/demo.md",
        "series: %s" % GROUP, "---", "", "# 卡 T-9001", ""])).encode("utf-8"))


def _run_check(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(CHECK), "--dir", str(root), "--json", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def test_fde_check_detects_revoked_attest(world):
    _prep(world)
    _key(world)
    assert _sign(world).returncode == 0
    _write_fde_fixture(world.hive1)
    p0 = _run_check(world.hive1)
    d0 = json.loads(p0.stdout)
    assert p0.returncode == 0, p0.stdout
    assert "attest_revoked" not in {i["code"] for i in d0["issues"]}

    rv = world.hive("discovery", "attest", "revoke", GROUP, "--reason", "吊销",
                    "--by", "王五")
    assert rv.returncode == 0, rv.stdout + rv.stderr

    p1 = _run_check(world.hive1)
    assert p1.returncode == 1
    d1 = json.loads(p1.stdout)
    codes = {i["code"] for i in d1["issues"]}
    assert "attest_revoked" in codes
    assert any(i["level"] == "ERROR" and "已吊销" in i["message"]
               for i in d1["issues"] if i["code"] == "attest_revoked")
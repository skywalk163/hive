"""T-1416 多角色会签判据：sign/renew --cosigner + cosigners + show + fde_check --require-cosign。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_check.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

DOC = """# Discovery：会签组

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


def _prep(world, group="demo-group", text=DOC) -> Path:
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    doc = d / f"{group}.md"
    body = text.replace("demo-group", group)
    doc.write_bytes(body.encode("utf-8"))
    return doc


def _sign(world, group="demo-group", by="张三", role="业务负责人",
          cosigners=None, check=True):
    args = ["discovery", "sign", group, "--by", by, "--role", role]
    for cs in cosigners or []:
        args += ["--cosigner", cs]
    return world.hive(*args, check=check)


def test_sign_with_cosigners_and_show(world):
    _prep(world)
    p = _sign(world, cosigners=["李四:交付负责人", "王五:技术负责人"])
    assert p.returncode == 0, p.stdout + p.stderr
    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    ev = rec["events"][0]
    assert ev["cosigners"] == [
        {"name": "李四", "role": "交付负责人"},
        {"name": "王五", "role": "技术负责人"},
    ]
    assert ev["signer"] == "张三" and ev["role"] == "业务负责人"
    assert hive_fde.verify_sign_chain(rec)["ok"] is True

    ps = world.hive("discovery", "show", "demo-group")
    assert ps.returncode == 0, ps.stdout + ps.stderr
    assert "会签人：李四（交付负责人）、王五（技术负责人）" in ps.stdout

    detail = world.hive_json("discovery", "show", "demo-group")
    assert detail["cosigners"] == [
        {"name": "李四", "role": "交付负责人"},
        {"name": "王五", "role": "技术负责人"},
    ]


def test_renew_with_cosigners_extends_chain(world):
    _prep(world)
    _sign(world)
    p = world.hive("discovery", "renew", "demo-group", "--by", "赵六",
                   "--role", "项目负责人", "--cosigner", "钱七:法务负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    assert len(rec["events"]) == 2
    e1, e2 = rec["events"]
    assert e2["action"] == "renew" and e2["prev_hash"] == e1["hash"]
    assert e2["cosigners"] == [{"name": "钱七", "role": "法务负责人"}]
    assert hive_fde.verify_sign_chain(rec)["ok"] is True


def test_sign_without_cosigner_keeps_old_event_shape(world):
    _prep(world, group="plain-group", text=DOC.replace("demo-group", "plain-group"))
    p = _sign(world, group="plain-group")
    assert p.returncode == 0, p.stdout + p.stderr
    rec = json.loads((world.hive1 / "discovery" / "plain-group.sign.json")
                     .read_text(encoding="utf-8"))
    ev = rec["events"][0]
    assert "cosigners" not in ev or ev.get("cosigners") == []

    ps = world.hive("discovery", "show", "plain-group")
    assert "会签人：无" in ps.stdout
    detail = world.hive_json("discovery", "show", "plain-group")
    assert detail["cosigners"] == []


def test_invalid_cosigner_formats_rejected(world):
    _prep(world)
    for bad in ("没有冒号", ":角色", "姓名:", " : "):
        r = _sign(world, cosigners=[bad], check=False)
        assert r.returncode != 0, bad
        assert "cosigner" in (r.stdout + r.stderr).lower(), bad
    assert not (world.hive1 / "discovery" / "demo-group.sign.json").exists()


# --------------------------------------------------------------------------- #
# fde_check --require-cosign
# --------------------------------------------------------------------------- #
PLAN_OK = """# 轻量计划：g1

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版 | 启动 | 基线 |
"""

DOC_G1 = """# Discovery：g1

> 当前状态：已签字
> 关联任务组：g1
> 业务负责人签字：张三（负责人）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏演示 | 1 周 |
| 成功标准 | 少做 3 次核对 | 可感知 |
| 业务负责人签字 | 张三（负责人） | 与机读行一致 |
| 当前状态 | 已签字 | 与机读行一致 |
| 关联任务组 | g1 | 与卡面一致 |
"""


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _card() -> str:
    return ("---\n"
            "id: T-3001\ntitle: 卡 T-3001\nrepo: hive\nstate: ready\n"
            "discovery_ref: discovery/g1.md\n"
            "discovery_status: signed\n"
            "business_outcome: 每周少做 3 次手工核对\n"
            "series: g1\n---\n\n# 卡 T-3001\n")


def _make_sign(doc_text: str, cosigners=None) -> str:
    ev = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": "2026-12-29T08:00:00+08:00", "note": "",
        "doc_sha256": hashlib.sha256(doc_text.encode("utf-8")).hexdigest(),
        "prev_hash": "",
    }
    if cosigners:
        ev["cosigners"] = cosigners
    ev["hash"] = hive_fde.sign_event_hash(ev)
    return json.dumps({
        "schema": "fde.sign/v1", "series": "g1", "doc": "discovery/g1.md",
        "events": [ev],
    }, ensure_ascii=False, indent=2)


def _fixture(tmp_path: Path, *, cosigners=None) -> Path:
    root = tmp_path / "coord"
    _write(root, "discovery/g1.md", DOC_G1)
    _write(root, "discovery/g1.sign.json", _make_sign(DOC_G1, cosigners))
    _write(root, "plans/g1-plan.md", PLAN_OK)
    _write(root, "tasks/T-3001.md", _card())
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


def test_require_cosign_warns_on_old_record(tmp_path):
    root = _fixture(tmp_path)
    # 默认不产生任何新告警
    p0, d0 = _json(root)
    assert p0.returncode == 0 and d0["issues"] == []
    assert d0["errors"] == 0 and d0["warnings"] == 0

    p1, d1 = _json(root, "--require-cosign")
    assert p1.returncode == 0, p1.stdout
    assert d1["warnings"] == 1
    issues = [i for i in d1["issues"] if i["code"] == "missing_cosigner"]
    assert len(issues) == 1 and issues[0]["level"] == "WARN"
    assert "g1" in issues[0]["message"]

    p2, d2 = _json(root, "--require-cosign", "--strict")
    assert p2.returncode == 1 and d2["ok"] is False


def test_require_cosign_passes_with_cosigners(tmp_path):
    root = _fixture(tmp_path, cosigners=[{"name": "李四", "role": "交付负责人"}])
    p, d = _json(root, "--require-cosign", "--strict")
    assert p.returncode == 0, p.stdout
    assert d["errors"] == 0 and d["warnings"] == 0
    assert all(i["code"] != "missing_cosigner" for i in d["issues"])


def test_real_fde_v02_sign_record_old_shape_still_ok():
    rec = json.loads((ROOT / "discovery" / "fde-v02.sign.json")
                     .read_text(encoding="utf-8"))
    vr = hive_fde.verify_sign_chain(rec)
    assert vr["ok"] is True
    assert "cosigners" not in (vr["latest"] or {}) or not vr["latest"].get("cosigners")
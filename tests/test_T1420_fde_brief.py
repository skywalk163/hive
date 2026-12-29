"""T-1420 `hive fde brief <组>` 一页 FDE 简报判据（只读，schema fde.brief/v1）。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde_brief  # noqa: E402
import hive_fde  # noqa: E402

DOC_G1 = """# Discovery：g1

> 当前状态：已签字
> 关联任务组：g1
> 业务负责人签字：skywalk（项目负责人）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 一页看清组状态 | 原话 |
| 真实问题假设 | 手工拼信息要半小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一条命令出简报 | 1 周 |
| 成功标准 | 5 分钟讲清进展 | 可感知 |
| 业务负责人签字 | skywalk（项目负责人） | 与机读行一致 |
| 当前状态 | 已签字 | 与机读行一致 |
| 关联任务组 | g1 | 与卡面一致 |
"""

LONG_LINE = ("这是一段很长的当前假设说明，用来验证简报里每节摘要只取首行并做截断处理，"
             "长度明显超过八十个字符的阈值，后面还有更多补充内容确保会被截断："
             "这一段继续补充说明背景、约束、风险、假设、验证方式与后续计划，务必超过上限。")

PLAN_G1 = f"""# 轻量计划：g1

## 当前假设

{LONG_LINE}

## 本阶段目标

1. 目标一。

## 验证路径

1. 路径一。

## 明确不做

- 不做无关事项。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-01 | 首版计划 | 启动 | 基线 |
| 2026-12-02 | 第二次调整 | 原因二 | 影响二 |
| 2026-12-03 | 第三次调整 | 原因三 | 影响三 |
| 2026-12-04 | 第四次调整 | 原因四 | 影响四 |
| 2026-12-05 | 第五次调整 | 原因五 | 影响五 |
| 2026-12-06 | 第六次调整 | 原因六 | 影响六 |
"""


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _card(tid: str, state: str, *, demo_ref=None, group="g1",
          ref=None, fde_card=True) -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}"]
    if fde_card:
        lines += [f"discovery_ref: {ref or ('discovery/' + group + '.md#signed')}",
                  "discovery_status: signed", "business_outcome: 一页看清进展"]
    if group:
        lines.append(f"series: {group}")
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _make_sign(doc_text: str) -> str:
    sha = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    e1 = {"seq": 1, "action": "sign", "signer": "skywalk", "role": "项目负责人",
          "at": "2026-12-28T10:00:00+08:00", "note": "",
          "doc_sha256": sha, "prev_hash": ""}
    e1["hash"] = hive_fde.sign_event_hash(e1)
    e2 = {"seq": 2, "action": "renew", "signer": "李四", "role": "交付负责人",
          "at": "2026-12-29T09:00:00+08:00", "note": "续签",
          "doc_sha256": sha, "prev_hash": e1["hash"],
          "cosigners": [{"name": "王五", "role": "技术负责人"}]}
    e2["hash"] = hive_fde.sign_event_hash(e2)
    return json.dumps({
        "schema": "fde.sign/v1", "series": "g1", "doc": "discovery/g1.md",
        "events": [e1, e2],
    }, ensure_ascii=False, indent=2)


def _full_fixture(root: Path) -> None:
    _write(root, "discovery/g1.md", DOC_G1)
    _write(root, "discovery/g1.sign.json", _make_sign(DOC_G1))
    proof = _write(root, "proofs/p.txt", "signed proof\n")
    _write(root, "discovery/g1.attest.json", json.dumps({
        "schema": "fde.attest/v1", "series": "g1", "doc": "discovery/g1.md",
        "attests": [{
            "seq": 1, "provider": "local-hmac", "signer": "王五",
            "at": "2026-12-29T09:30:00+08:00",
            "doc_sha256": hashlib.sha256(DOC_G1.encode("utf-8")).hexdigest(),
            "proof": "proofs/p.txt",
            "proof_sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
            "note": "线下原件",
        }],
    }, ensure_ascii=False, indent=2))
    _write(root, "contracts/g1.json", json.dumps({
        "schema": "fde.contract/v1", "series": "g1", "customer": "客户A",
        "contract_no": "HT-2026-001", "scope": "一页简报交付",
        "start": "2026-12-01", "end": "2027-03-31", "status": "active",
        "deliverables": ["简报", "巡检"],
    }, ensure_ascii=False, indent=2))
    _write(root, "tenants/t-a.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t-a", "name": "客户A租户",
        "series": ["g1", "other"], "status": "active",
    }, ensure_ascii=False, indent=2))
    _write(root, "tenants/t-b.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t-b", "name": "别的租户",
        "series": ["z-group"], "status": "active",
    }, ensure_ascii=False, indent=2))
    _write(root, "plans/g1-plan.md", PLAN_G1)
    _write(root, "tasks/T-1001.md", _card("T-1001", "done", demo_ref="docs/demo.md"))
    _write(root, "tasks/T-1002.md", _card("T-1002", "done"))
    _write(root, "tasks/T-1003.md", _card("T-1003", "assigned"))
    _write(root, "tasks/T-1004.md", _card("T-1004", "blocked"))
    _write(root, "tasks/T-1005.md", _card("T-1005", "ready"))
    _write(root, "tasks/archive/2026-12/T-9999.md",
           _card("T-9999", "done", group="g1"))
    _write(root, "tasks/T-2001.md", _card("T-2001", "done", group="g1",
                                          fde_card=False))
    _write(root, "tasks/T-3001.md",
           _card("T-3001", "done", group="other",
                 ref="discovery/other.md#signed"))


def test_brief_full_sample_cli_and_json(world):
    _full_fixture(world.hive1)

    pm = world.hive("fde", "brief", "g1")
    assert pm.returncode == 0, pm.stdout + pm.stderr
    out = pm.stdout
    assert "# FDE 简报：g1" in out
    assert "已签字（signed）" in out
    assert "skywalk（项目负责人）" in out
    assert "王五（技术负责人）" in out
    assert "renew" in out and "2026-12-29T09:00:00+08:00" in out
    assert "共 1 条" in out and "local-hmac" in out
    assert "客户A" in out and "HT-2026-001" in out
    assert "一页简报交付" in out and "2026-12-01~2027-03-31" in out
    assert "简报、巡检" in out
    assert "t-a（客户A租户，active）" in out
    assert "当前假设：" in out and out.count("…") >= 1
    assert "变更记录 6 条" in out
    assert "第六次调整" in out and "首版计划" not in out
    assert "total：5 · done：2 · running：1 · blocked：1" in out
    assert "T-1002" in out and "T-1001" in out

    data = world.hive_json("fde", "brief", "g1")
    assert data["schema"] == "fde.brief/v1"
    for key in ("series", "status", "signer", "cosigners", "latest_event",
                "attest", "contract", "tenant", "plan", "cards",
                "blocked_cards", "pending_demo", "available_cards",
                "recent_changes"):
        assert key in data, key
    assert data["series"] == "g1"
    assert data["status"] == "signed"
    assert data["signer"] == "skywalk（项目负责人）"
    assert data["cosigners"] == [{"name": "王五", "role": "技术负责人"}]
    assert data["latest_event"]["action"] == "renew"
    assert data["latest_event"]["seq"] == 2
    assert data["attest"]["exists"] is True and data["attest"]["count"] == 1
    assert data["attest"]["latest"]["provider"] == "local-hmac"
    assert data["contract"]["customer"] == "客户A"
    assert data["contract"]["contract_no"] == "HT-2026-001"
    assert [t["tenant"] for t in data["tenant"]] == ["t-a"]
    assert data["plan"]["exists"] is True
    assert data["plan"]["change_count"] == 6
    assert len(data["plan"]["sections"]) == 5
    assert len(data["plan"]["sections"][0]["summary"]) <= 81
    assert data["plan"]["sections"][0]["summary"].endswith("…")
    assert data["cards"] == {"total": 5, "done": 2, "running": 1, "blocked": 1}
    assert data["blocked_cards"] == ["T-1004"]
    assert data["pending_demo"] == ["T-1002"]
    assert data["available_cards"] == ["T-1001"]
    assert len(data["recent_changes"]) == 5
    assert data["recent_changes"][-1]["change"] == "第六次调整"

    # 组不存在：非零退出
    pbad = world.hive("fde", "brief", "no-such-group", check=False)
    assert pbad.returncode != 0
    assert "没有 Discovery 文档" in (pbad.stdout + pbad.stderr)

    # help 可见 brief
    ph = world.hive("fde", "--help")
    assert "brief" in ph.stdout


def test_brief_empty_extras_do_not_crash(tmp_path):
    root = tmp_path / "coord"
    _write(root, "discovery/empty-group.md",
           "# Discovery：empty\n\n> 当前状态：待访谈\n"
           "> 关联任务组：empty-group\n> 业务负责人签字：（待签）\n")
    data = hive_fde_brief.build_brief(root, "empty-group")
    assert data["schema"] == "fde.brief/v1"
    assert data["cosigners"] == []
    assert data["latest_event"] is None
    assert data["attest"] == {"exists": False, "count": 0, "latest": None}
    assert data["contract"] is None
    assert data["tenant"] == []
    assert data["plan"] == {"exists": False, "sections": [], "change_count": 0}
    assert data["cards"] == {"total": 0, "done": 0, "running": 0, "blocked": 0}
    assert data["blocked_cards"] == [] and data["pending_demo"] == []
    assert data["available_cards"] == [] and data["recent_changes"] == []

    text = hive_fde_brief.format_brief(data)
    assert "未登记外部签署凭证" in text
    assert "未建档" in text
    assert "未归属" in text
    assert "计划：无" in text


def test_brief_is_read_only(tmp_path):
    root = tmp_path / "coord"
    _full_fixture(root)

    def snap():
        out = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                st = p.stat()
                out[str(p.relative_to(root))] = (
                    st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        return out

    before = snap()
    data = hive_fde_brief.build_brief(root, "g1")
    _ = hive_fde_brief.format_brief(data)
    assert snap() == before
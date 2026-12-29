"""T-1393 scripts/fde_digest.py 判据（临时协调仓夹具，不需要 git）。

夹具：两个 Discovery 组（alpha 已签字 + 计划 4 条变更 + 签字记录 + 多状态 FDE 卡；beta 无 FDE 卡），
外加模板（应跳过）、archive 卡（应跳过）、非 FDE 老卡（应跳过）、tasks/<project>/ 嵌套卡（应计入）。
覆盖：Markdown 关键小节 / 数字、--json 结构、--group 过滤、--out 落盘、--limit 截断、空仓不报错、只读。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_digest.py"


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    # LF 行尾写盘（T-1423）：跨平台夹具字节稳定。
    p.write_bytes(text.encode("utf-8"))
    return p


def _doc(series: str, status: str, signer: str, title: str = "") -> str:
    return (
        f"# Discovery：{title or series}\n\n"
        f"> 当前状态：{status}\n"
        f"> 关联任务组：{series}\n"
        f"> 业务负责人签字：{signer}\n")


def _card(tid: str, *, series: str, state: str, ref: str | None,
          status: str | None = "signed", outcome: str | None = "业务结果",
          demo_ref: str | None = None, title: str | None = None) -> str:
    lines = ["---", f"id: {tid}", f"title: {title or '卡 ' + tid}",
             "repo: hive", f"state: {state}"]
    if series:
        lines.append(f"series: {series}")
    if ref is not None:
        lines.append(f"discovery_ref: {ref}")
    if status is not None:
        lines.append(f"discovery_status: {status}")
    if outcome is not None:
        lines.append(f"business_outcome: {outcome}")
    if demo_ref is not None:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


PLAN_ALPHA = """# 轻量计划：alpha

## 当前假设

假设文本。

## 本阶段目标

1. 目标。

## 验证路径

1. 路径。

## 明确不做

- 不做无关事项。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-01 | 首版计划 | 启动 | 基线 |
| 2026-12-02 | 第二次调整 | 原因二 | 影响二 |
| 2026-12-03 | 第三次调整 | 原因三 | 影响三 |
| 2026-12-04 | 第四次调整 | 原因四 | 影响四 |
"""


def _fixture(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    _write(root, "discovery/_template.md",
           "# Discovery：<客户 / 业务场景名>\n\n> 当前状态：待访谈\n"
           "> 关联任务组：<series 名>\n> 业务负责人签字：<姓名>（<角色>）\n")
    _write(root, "discovery/alpha.md", _doc("alpha", "已签字", "张三（负责人）", "Alpha"))
    _write(root, "discovery/alpha.sign.json", json.dumps({
        "schema": "fde.sign/v1", "series": "alpha", "doc": "discovery/alpha.md",
        "events": [
            {"seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
             "at": "2026-12-01T10:00:00+08:00"},
            {"seq": 2, "action": "sign", "signer": "张三", "role": "负责人",
             "at": "2026-12-10T10:00:00+08:00"},
        ],
    }, ensure_ascii=False))
    _write(root, "plans/alpha-plan.md", PLAN_ALPHA)
    _write(root, "discovery/beta.md", _doc("beta", "假设待验证", "李四（负责人）", "Beta"))

    ref = "discovery/alpha.md#signed"
    # done + demo_ref → 已可用
    _write(root, "tasks/T-2001.md", _card(
        "T-2001", series="alpha", state="done", ref=ref,
        demo_ref="https://example.com/demo/2001"))
    # done 无 demo_ref → 待补 demo
    _write(root, "tasks/T-2002.md", _card(
        "T-2002", series="alpha", state="done", ref=ref))
    # running / assigned → running
    _write(root, "tasks/T-2003.md", _card(
        "T-2003", series="alpha", state="running", ref=ref))
    _write(root, "tasks/T-2004.md", _card(
        "T-2004", series="alpha", state="assigned", ref=ref))
    # blocked 状态 → blocked 统计
    _write(root, "tasks/T-2005.md", _card(
        "T-2005", series="alpha", state="blocked", ref=ref))
    # pending 门禁阻塞 → gate_blocked
    _write(root, "tasks/T-2006.md", _card(
        "T-2006", series="alpha", state="ready", ref="discovery/alpha.md",
        status="pending"))
    # signed 的 ready 卡不受门禁阻塞（反证：不能把所有未完成卡都算阻塞）
    _write(root, "tasks/T-2007.md", _card(
        "T-2007", series="alpha", state="ready", ref=ref))
    # 非 FDE 老卡：即使 series 同组也不计入
    _write(root, "tasks/T-2008.md", _card(
        "T-2008", series="alpha", state="done", ref=None, status=None, outcome=None))
    # archive 跳过
    _write(root, "tasks/archive/2026-12/T-2099.md", _card(
        "T-2099", series="alpha", state="done", ref="discovery/alpha.md",
        status="pending"))
    # 嵌套项目目录 → 计入（done + demo_ref，相对路径 demo_ref）
    _write(root, "tasks/hiveteam/T-2010.md", _card(
        "T-2010", series="alpha", state="done", ref=ref,
        demo_ref="examples/demo/2010.html"))
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


def _alpha(data: dict) -> dict:
    return next(g for g in data["groups"] if g["group"] == "alpha")


# --------------------------------------------------------------------------- #
# Markdown 输出
# --------------------------------------------------------------------------- #
def test_md_default_and_explicit_md(tmp_path):
    root = _fixture(tmp_path)
    p = _run(root)
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout
    assert "## 组：alpha" in out
    assert "## 组：beta" in out
    # alpha：状态 / 签字人 / 签字记录 / 卡统计
    assert "Discovery 状态：已签字（signed）" in out
    assert "业务负责人签字：张三（负责人）" in out
    assert "签字记录：有（events=2，最近 sign @2026-12-10T10:00:00+08:00 by 张三）" in out
    assert "卡统计：total 8 · done 3 · running 2 · blocked 1" in out
    assert "计划：有（变更记录 4 条）" in out
    # 计划变更最近 3 条：12-01 不应出现，12-02/03/04 出现
    assert "| 2026-12-02 | 第二次调整 |" in out
    assert "| 2026-12-03 | 第三次调整 |" in out
    assert "| 2026-12-04 | 第四次调整 |" in out
    assert "| 2026-12-01 | 首版计划 |" not in out
    # 门禁阻塞卡（含固定原因）；signed 的 ready 卡不算阻塞
    assert "### 被门禁阻塞（1）" in out
    assert "- T-2006 卡 T-2006：等待 Discovery 签字" in out
    assert "T-2007 卡 T-2007：等待" not in out
    assert "### 待补 demo（1）" in out and "- T-2002 卡 T-2002" in out
    assert "### 已可用（2）" in out
    assert "- T-2001 卡 T-2001（demo: https://example.com/demo/2001）" in out
    assert "- T-2010 卡 T-2010（demo: examples/demo/2010.html）" in out
    # 非 FDE 老卡 / archive 卡不进任何列表
    assert "T-2008" not in out
    assert "T-2099" not in out
    # beta：无 FDE 卡提示，exit 0
    assert "本组暂无 FDE 卡" in out
    assert "签字记录：无" in out

    pm = _run(root, "--md")
    assert pm.returncode == 0
    # 两次独立进程调用可能跨秒：比较时忽略「生成时间」这一行，其余输出须完全一致。
    def _no_ts(text: str) -> str:
        return "\n".join(ln for ln in text.splitlines() if not ln.startswith("- 生成时间："))

    assert _no_ts(pm.stdout) == _no_ts(out), "--md 应与缺省输出一致（忽略生成时间戳）"


# --------------------------------------------------------------------------- #
# --json 结构
# --------------------------------------------------------------------------- #
def test_json_structure_and_values(tmp_path):
    root = _fixture(tmp_path)
    p, data = _json(root)
    assert p.returncode == 0, p.stdout + p.stderr
    assert data["schema"] == "fde.digest/v1"
    assert data["group_filter"] is None
    assert [g["group"] for g in data["groups"]] == ["alpha", "beta"]

    a = _alpha(data)
    assert a["doc"] == "discovery/alpha.md"
    assert a["discovery_status"] == "signed"
    assert a["discovery_status_raw"] == "已签字"
    assert a["doc_series"] == "alpha"
    assert a["signer"] == "张三（负责人）"
    assert a["sign_record_exists"] is True
    assert a["sign_record"]["events"] == 2
    assert a["sign_record"]["latest"] == {
        "action": "sign", "at": "2026-12-10T10:00:00+08:00", "signer": "张三"}
    assert a["plan_exists"] is True
    assert a["plan_changes_total"] == 4
    assert [r["date"] for r in a["plan_changes_recent"]] == [
        "2026-12-02", "2026-12-03", "2026-12-04"]
    assert a["plan_changes_recent"][-1] == {
        "date": "2026-12-04", "change": "第四次调整",
        "reason": "原因四", "impact": "影响四"}
    assert a["cards"] == {"total": 8, "done": 3, "running": 2, "blocked": 1}
    assert a["empty"] is False and a["empty_note"] == ""
    assert [c["id"] for c in a["gate_blocked"]] == ["T-2006"]
    assert a["gate_blocked"][0]["reason"] == "等待 Discovery 签字"
    assert a["gate_blocked"][0]["state"] == "ready"
    assert [c["id"] for c in a["demo_pending"]] == ["T-2002"]
    assert [c["id"] for c in a["demo_ready"]] == ["T-2001", "T-2010"]
    assert [c["demo_ref"] for c in a["demo_ready"]] == [
        "https://example.com/demo/2001", "examples/demo/2010.html"]

    b = next(g for g in data["groups"] if g["group"] == "beta")
    assert b["discovery_status"] == "pending"
    assert b["discovery_status_raw"] == "假设待验证"
    assert b["signer"] == "李四（负责人）"
    assert b["sign_record_exists"] is False and b["sign_record"] is None
    assert b["plan_exists"] is False and b["plan_changes_recent"] == []
    assert b["cards"] == {"total": 0, "done": 0, "running": 0, "blocked": 0}
    assert b["empty"] is True and b["empty_note"] == "本组暂无 FDE 卡"
    assert b["gate_blocked"] == [] and b["demo_pending"] == [] and b["demo_ready"] == []


# --------------------------------------------------------------------------- #
# --group 过滤
# --------------------------------------------------------------------------- #
def test_group_filter_limits_to_one_group(tmp_path):
    root = _fixture(tmp_path)
    p, data = _json(root, "--group", "alpha")
    assert p.returncode == 0, p.stdout + p.stderr
    assert data["group_filter"] == "alpha"
    assert [g["group"] for g in data["groups"]] == ["alpha"]

    p2 = _run(root, "--group", "beta")
    assert p2.returncode == 0
    assert "## 组：beta" in p2.stdout and "## 组：alpha" not in p2.stdout
    assert "本组暂无 FDE 卡" in p2.stdout

    missing = _run(root, "--group", "no-such-group")
    assert missing.returncode != 0
    assert "没有 Discovery 文档" in missing.stderr
    bad = _run(root, "--group", "Bad_Name")
    assert bad.returncode != 0
    assert "非法组名" in bad.stderr


# --------------------------------------------------------------------------- #
# --out / --limit
# --------------------------------------------------------------------------- #
def test_out_writes_file_and_stdout_matches(tmp_path):
    root = _fixture(tmp_path)
    out_file = tmp_path / "out" / "digest.md"
    p = _run(root, "--out", str(out_file))
    assert p.returncode == 0, p.stdout + p.stderr
    assert out_file.is_file()
    written = out_file.read_text(encoding="utf-8")
    assert written == p.stdout
    assert "## 组：alpha" in written and "本组暂无 FDE 卡" in written
    assert b"\r\n" not in out_file.read_bytes()

    out_json = tmp_path / "out" / "digest.json"
    pj = _run(root, "--json", "--out", str(out_json))
    assert pj.returncode == 0
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert [g["group"] for g in parsed["groups"]] == ["alpha", "beta"]
    assert parsed["schema"] == "fde.digest/v1"


def test_limit_truncates_card_lists_with_total_counts(tmp_path):
    root = _fixture(tmp_path)
    p = _run(root, "--limit", "1")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "### 已可用（2）" in p.stdout
    assert "- T-2001 卡 T-2001" in p.stdout
    assert "- T-2010 卡 T-2010" not in p.stdout
    assert "…另有 1 条" in p.stdout

    pj, data = _json(root, "--limit", "1")
    assert pj.returncode == 0
    a = _alpha(data)
    assert a["demo_ready_total"] == 2 and len(a["demo_ready"]) == 1
    assert a["demo_ready"][0]["id"] == "T-2001"
    assert a["gate_blocked_total"] == 1 and len(a["gate_blocked"]) == 1
    assert a["demo_pending_total"] == 1

    # --limit 0 = 不限
    _p0, data0 = _json(root, "--limit", "0")
    assert len(_alpha(data0)["demo_ready"]) == 2
    neg = _run(root, "--limit", "-1")
    assert neg.returncode != 0


# --------------------------------------------------------------------------- #
# 空仓 / 只读 / 错误目录
# --------------------------------------------------------------------------- #
def test_empty_repo_ok(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    p = _run(empty)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "没有 Discovery 文档" in p.stdout
    pj, data = _json(empty)
    assert pj.returncode == 0
    assert data["groups"] == []

    # 只有模板没有正式文档：同样是空仓
    _write(empty, "discovery/_template.md", _doc("<series 名>", "待访谈", "<姓名>"))
    p2, data2 = _json(empty)
    assert p2.returncode == 0
    assert data2["groups"] == []


def test_missing_dir_returns_nonzero(tmp_path):
    p = _run(tmp_path / "nope")
    assert p.returncode != 0
    assert "不存在" in p.stderr


def test_digest_is_read_only_on_coordinator_repo(tmp_path):
    root = _fixture(tmp_path)

    def snapshot():
        return sorted((str(p.relative_to(root)), p.stat().st_size,
                       p.stat().st_mtime_ns)
                      for p in root.rglob("*") if p.is_file())

    before = snapshot()
    p = _run(root)
    assert p.returncode == 0, p.stdout + p.stderr
    pj = _run(root, "--json")
    assert pj.returncode == 0
    out_file = tmp_path / "outside" / "digest.md"
    po = _run(root, "--out", str(out_file))
    assert po.returncode == 0
    assert snapshot() == before, "只读巡检不得改动协调仓内任何文件"
    assert out_file.is_file()
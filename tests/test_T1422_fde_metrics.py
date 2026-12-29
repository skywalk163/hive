"""T-1422 scripts/fde_digest.py --metrics 判据（fde.metrics/v1）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_digest.py"


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _doc(series: str, status: str = "已签字") -> str:
    return (f"# Discovery：{series}\n\n"
            f"> 当前状态：{status}\n"
            f"> 关联任务组：{series}\n"
            f"> 业务负责人签字：张三（负责人）\n")


def _card(tid: str, *, series: str, state: str, created: str,
          demo_ref: str | None = None) -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}", f"series: {series}",
             f"discovery_ref: discovery/{series}.md#signed",
             "discovery_status: signed", "business_outcome: 业务结果",
             f"created: {created}"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _fixture(tmp_path: Path):
    root = tmp_path / "coord"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    sign_at = now - timedelta(days=2, hours=1)
    sign_iso = sign_at.isoformat()
    first_created = (sign_at + timedelta(hours=3)).isoformat()
    later_created = (sign_at + timedelta(hours=10)).isoformat()

    _write(root, "discovery/alpha.md", _doc("alpha", "已签字"))
    _write(root, "discovery/alpha.sign.json", json.dumps({
        "schema": "fde.sign/v1", "series": "alpha", "doc": "discovery/alpha.md",
        "events": [
            {"seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
             "at": (sign_at - timedelta(days=5)).isoformat()},
            {"seq": 2, "action": "renew", "signer": "张三", "role": "负责人",
             "at": sign_iso},
        ],
    }, ensure_ascii=False))
    _write(root, "tasks/T-2001.md", _card(
        "T-2001", series="alpha", state="done", created=first_created,
        demo_ref="https://example.com/demo/2001"))
    _write(root, "tasks/T-2002.md", _card(
        "T-2002", series="alpha", state="done", created=later_created))
    _write(root, "tasks/T-2003.md", _card(
        "T-2003", series="alpha", state="running", created=later_created))
    _write(root, "tasks/T-2004.md", _card(
        "T-2004", series="alpha", state="assigned", created=later_created))
    _write(root, "tasks/T-2005.md", _card(
        "T-2005", series="alpha", state="blocked", created=later_created))
    _write(root, "results/T-2001.json", json.dumps({"duration_s": 100}))
    _write(root, "results/T-2002.json", json.dumps({"duration_s": 200}))
    _write(root, "results/T-2003.json", json.dumps({"duration_s": 50}))

    # 空组（无卡无签字）
    _write(root, "discovery/beta.md", _doc("beta", "待访谈"))

    # 签字晚于首卡建卡 → sign_to_first_card_hours 应为 null
    gamma_sign = now - timedelta(hours=2)
    _write(root, "discovery/gamma.md", _doc("gamma", "已签字"))
    _write(root, "discovery/gamma.sign.json", json.dumps({
        "schema": "fde.sign/v1", "series": "gamma", "doc": "discovery/gamma.md",
        "events": [{"seq": 1, "action": "sign", "signer": "张三",
                    "role": "负责人", "at": gamma_sign.isoformat()}],
    }, ensure_ascii=False))
    _write(root, "tasks/T-3001.md", _card(
        "T-3001", series="gamma", state="done",
        created=(gamma_sign - timedelta(days=2)).isoformat()))
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _metrics(root: Path, *args):
    p = _run(root, "--metrics", "--json", *args)
    assert p.returncode == 0, p.stdout + p.stderr
    return p, json.loads(p.stdout)


def test_metrics_group_all_fields(tmp_path):
    root = _fixture(tmp_path)
    p, m = _metrics(root, "--group", "alpha")
    assert m["schema"] == "fde.metrics/v1"
    assert m["group"] == "alpha"
    assert m["cards_total"] == 5
    assert m["done"] == 2 and m["running"] == 2 and m["blocked"] == 1
    assert m["demo_covered_done"] == 1
    assert m["demo_coverage"] == 0.5
    assert m["avg_done_seconds"] == 150.0
    assert m["sign_to_first_card_hours"] == 3.0
    assert m["sign_age_days"] == 2


def test_metrics_empty_group_nulls(tmp_path):
    root = _fixture(tmp_path)
    p, m = _metrics(root, "--group", "beta")
    assert m["schema"] == "fde.metrics/v1"
    assert m["cards_total"] == 0 and m["done"] == 0
    assert m["running"] == 0 and m["blocked"] == 0
    assert m["demo_covered_done"] == 0
    assert m["demo_coverage"] is None
    assert m["avg_done_seconds"] is None
    assert m["sign_to_first_card_hours"] is None
    assert m["sign_age_days"] is None


def test_metrics_negative_sign_to_card_is_null(tmp_path):
    root = _fixture(tmp_path)
    p, m = _metrics(root, "--group", "gamma")
    assert m["sign_to_first_card_hours"] is None
    assert m["sign_age_days"] == 0
    assert m["demo_coverage"] == 0.0
    assert m["avg_done_seconds"] is None  # 无 results 文件


def test_metrics_markdown_output(tmp_path):
    root = _fixture(tmp_path)
    p = _run(root, "--group", "alpha", "--metrics")
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout
    assert "# FDE 周期度量" in out
    assert "demo 覆盖率：50.0%" in out
    assert "150.0" in out and "3.0" in out and "2 天" in out
    pb = _run(root, "--group", "beta", "--metrics")
    assert pb.returncode == 0
    assert "不适用" in pb.stdout and "无数据" in pb.stdout


def test_metrics_without_group_aggregates(tmp_path):
    root = _fixture(tmp_path)
    p, m = _metrics(root)
    assert m["schema"] == "fde.metrics/v1"
    assert m["group"] is None
    # alpha 5 卡 + gamma 1 卡
    assert m["cards_total"] == 6
    assert m["done"] == 3 and m["running"] == 2 and m["blocked"] == 1
    assert m["demo_covered_done"] == 1
    assert m["demo_coverage"] == round(1 / 3, 10) or abs(m["demo_coverage"] - 1 / 3) < 1e-9
    assert m["avg_done_seconds"] == 150.0
    # alpha=3.0 小时，gamma=null → 平均 3.0
    assert m["sign_to_first_card_hours"] == 3.0
    assert m["sign_age_days"] == 0


def test_metrics_missing_group_returns_2(tmp_path):
    root = _fixture(tmp_path)
    p = _run(root, "--group", "nope", "--metrics", "--json")
    assert p.returncode == 2
    assert "没有 Discovery 文档" in p.stderr


def test_without_metrics_output_regression_unchanged(tmp_path):
    root = _fixture(tmp_path)
    # --json 仍是 fde.digest/v1（无 metrics 字段）
    p = _run(root, "--group", "alpha", "--json")
    assert p.returncode == 0, p.stderr
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.digest/v1"
    assert "groups" in data
    assert "demo_coverage" not in data
    # 缺省 Markdown 仍是「FDE 进展摘要」
    pm = _run(root, "--group", "alpha")
    assert pm.returncode == 0
    assert "# FDE 进展摘要" in pm.stdout
    assert "# FDE 周期度量" not in pm.stdout
    assert "demo 覆盖率" not in pm.stdout


def test_metrics_out_file(tmp_path):
    root = _fixture(tmp_path)
    out_file = tmp_path / "metrics.json"
    p = _run(root, "--group", "alpha", "--metrics", "--json", "--out", str(out_file))
    assert p.returncode == 0
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["schema"] == "fde.metrics/v1"
    assert data["cards_total"] == 5
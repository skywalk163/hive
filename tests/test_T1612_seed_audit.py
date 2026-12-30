"""T-1612：scripts/seed_audit.py seed 泄漏审计。

钉住：
1. 干净 seed 目录通过（含 examples/docs/tests 下示例 T-xxxx.md、proofs/pilot-demo.key 豁免）；
2. 假 T-9999 卡 / results/inbox/drafts 非空 / .hive 运行数据 / 密钥文件名 / 正文 token 各自报错，
   exit 1，且输出不打印命中明文；
3. 绝对路径泄漏是 warning：默认不失败，--strict 才失败；
4. JSON 输出 schema=hive.seed.audit/v1，含 ok/checked/issues。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "seed_audit.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _clean_seed(tmp: Path) -> Path:
    d = tmp / "seed"
    (d / "tasks").mkdir(parents=True)
    (d / "results").mkdir()
    (d / "discovery").mkdir()
    (d / "examples").mkdir()
    (d / "docs").mkdir()
    (d / "proofs").mkdir()
    (d / "hive.py").write_text("VERSION = '1.0.0'\n", encoding="utf-8")
    (d / "README.md").write_text("# hive\n", encoding="utf-8")
    (d / "tasks" / ".gitkeep").write_text("", encoding="utf-8")
    (d / "tasks" / "_template.md").write_text("tpl\n", encoding="utf-8")
    (d / "results" / ".gitkeep").write_text("", encoding="utf-8")
    (d / "discovery" / "_template.md").write_text("tpl\n", encoding="utf-8")
    (d / "examples" / "T-9101.md").write_text("---\nid: T-9101\n---\n", encoding="utf-8")
    (d / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
    (d / "proofs" / "pilot-demo.key").write_text("demo-not-secret\n", encoding="utf-8")
    return d


def test_clean_seed_passes_strict(tmp_path):
    d = _clean_seed(tmp_path)
    r = _run("--dir", str(d), "--strict", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["schema"] == "hive.seed.audit/v1"
    assert res["ok"] is True and res["strict"] is True
    assert res["checked"] >= 9
    assert res["issues"] == []


def test_fake_live_card_fails(tmp_path):
    d = _clean_seed(tmp_path)
    (d / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\n", encoding="utf-8")
    r = _run("--dir", str(d), "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert res["ok"] is False
    assert any(i["code"] == "live_task_card" and i["path"] == "tasks/T-9999.md"
               for i in res["issues"])


def test_results_inbox_drafts_non_empty_fail(tmp_path):
    d = _clean_seed(tmp_path)
    (d / "results" / "T-9999.json").write_text("{}", encoding="utf-8")
    (d / "inbox" / "a").mkdir(parents=True)
    (d / "inbox" / "a" / "msg.md").write_text("x", encoding="utf-8")
    (d / "drafts").mkdir()
    (d / "drafts" / "T-1.md").write_text("draft", encoding="utf-8")
    r = _run("--dir", str(d), "--json")
    assert r.returncode == 1
    codes = {i["code"] for i in json.loads(r.stdout)["issues"]}
    assert {"live_results", "live_inbox", "live_drafts"} <= codes


def test_hive_runtime_data_fails(tmp_path):
    d = _clean_seed(tmp_path)
    (d / ".hive").mkdir()
    (d / ".hive" / "status-cache.json").write_text("{}", encoding="utf-8")
    r = _run("--dir", str(d), "--json")
    assert r.returncode == 1
    codes = {i["code"] for i in json.loads(r.stdout)["issues"]}
    assert "hive_runtime" in codes


def test_secret_file_and_content_fail_without_echo(tmp_path):
    d = _clean_seed(tmp_path)
    (d / ".env").write_text("SECRET=abc\n", encoding="utf-8")
    (d / "deploy.key").write_text("dummy\n", encoding="utf-8")
    fake_token = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
    (d / "docs" / "leak.md").write_text(f"token = {fake_token}\n", encoding="utf-8")
    r = _run("--dir", str(d), "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    codes = {i["code"] for i in res["issues"]}
    assert "secret_file" in codes
    assert "secret_content:github_token" in codes
    assert fake_token not in r.stdout + r.stderr
    assert fake_token not in json.dumps(res, ensure_ascii=False)


def test_abs_path_warning_only_fails_strict(tmp_path):
    d = _clean_seed(tmp_path)
    home = str(Path.home())
    (d / "notes.txt").write_text(f"workdir: {home}/secret-project/hive\n", encoding="utf-8")
    r = _run("--dir", str(d), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True
    warns = [i for i in res["issues"] if i.get("severity") == "warning"]
    assert any(i["code"] == "abs_path" and i["path"] == "notes.txt" for i in warns)
    assert home not in r.stdout  # 不回显具体绝对路径
    r2 = _run("--dir", str(d), "--strict", "--json")
    assert r2.returncode == 1
    assert json.loads(r2.stdout)["ok"] is False

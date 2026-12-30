"""T-1641：中转演练脚本 scripts/artifact_relay_demo.py 端到端测试。

钉住：
1. 1MB 合成数据 + fake OpenI 后端跑通 add→stage→push→pull→verify，退出 0；
2. 结果 JSON（schema hive.artifact.demo/v1）含 steps/handoff(hive.artifact.handoff/v1)/
   pull/cleanup；handoff 字段齐备且 status=uploaded；拉回文件 sha 与源一致；
3. 显式 --tmp 保留现场（输入/下载/指针文件），自动临时目录结束时清理（temp_removed）；
4. Windows/POSIX 路径分隔符与含空格路径可用；
5. 参数错误 exit 2 且给出 ok=false 的 JSON；人类可读输出含步骤与 handoff；
6. 安全：继承环境里的真实 OPENI_* 被剥离（哪怕给了假 OPENI_TOKEN 也不会用/不会出现在
   任何输出与落盘文件里）。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "artifact_relay_demo.py"
DUMMY_TOKEN = "demo-OPENI-SECRET-token-should-never-appear"


def _env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HIVE_OPENI")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    # 故意塞入假的“真实”凭据与不可达地址：demo 必须剥离它们走 fake 后端
    env["OPENI_TOKEN"] = DUMMY_TOKEN
    env["OPENI_API_BASE"] = "http://127.0.0.1:9"
    env.update(extra)
    return env


def _run(*args, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env or _env())


def test_demo_1mb_json_end_to_end_auto_tmp():
    r = _run("--size", "1", "--json")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["schema"] == "hive.artifact.demo/v1"
    assert doc["ok"] is True
    assert doc["size_bytes"] == 1024 * 1024
    assert doc["sha256"] and len(doc["sha256"]) == 64
    assert [s["step"] for s in doc["steps"]] == ["add", "stage", "push", "pull",
                                                 "verify"]
    assert all(s["ok"] for s in doc["steps"])
    stage_detail = doc["steps"][1]["detail"]
    assert stage_detail["chunks"] >= 4  # 1MB / 256KB
    handoff = doc["handoff"]
    assert handoff["schema"] == "hive.artifact.handoff/v1"
    for k in ("artifact_id", "task", "kind", "name", "sha256", "size",
              "backend", "remote_ref", "download_cmd", "openi_url_info",
              "status"):
        assert k in handoff, k
    assert handoff["artifact_id"] == "t-1641-dataset-synthetic-demo"
    assert handoff["task"] == "T-1641" and handoff["kind"] == "dataset"
    assert handoff["name"] == "synthetic-demo"
    assert handoff["sha256"] == doc["sha256"]
    assert handoff["size"] == 1024 * 1024
    assert handoff["backend"] == "openi" and handoff["status"] == "uploaded"
    assert handoff["remote_ref"] == (
        "openi://dataset/demo/datasets/synthetic-demo.bin")
    assert "pull t-1641-dataset-synthetic-demo" in handoff["download_cmd"]
    assert doc["pull"]["ok"] is True and doc["pull"]["verified"] is True
    assert doc["pull"]["bytes"] == 1024 * 1024
    # 自动临时目录：清理结果如实记录并已删除
    cleanup = doc["cleanup"]
    assert cleanup["temp_removed"] is True
    assert cleanup["workdir_kept"] is False
    assert not Path(doc["workdir"]).exists()
    # 不泄露也不使用继承环境里的假令牌
    assert DUMMY_TOKEN not in r.stdout and DUMMY_TOKEN not in r.stderr


def test_demo_explicit_tmp_keeps_files_and_is_rerunnable(tmp_path):
    work = tmp_path / "demo work dir"  # 含空格路径
    r = _run("--tmp", str(work), "--size", "0.25", "--json")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["ok"] is True and doc["size_bytes"] == 256 * 1024
    assert Path(doc["workdir"]) == work.resolve()
    # 源数据 / 拉回文件 / 指针都在，sha 一致
    src = work / "input" / "synthetic-demo.bin"
    pulled = work / "downloads" / "synthetic-demo.bin"
    assert src.stat().st_size == 256 * 1024
    assert pulled.read_bytes() == src.read_bytes()
    assert hashlib.sha256(pulled.read_bytes()).hexdigest() == doc["sha256"]
    ptr = json.loads((work / "coord" / "artifacts" /
                      "t-1641-dataset-synthetic-demo.json").read_text(
                          encoding="utf-8"))
    assert ptr["state"] == "uploaded" and ptr["backend"] == "openi"
    assert ptr["remote_ref"] == doc["handoff"]["remote_ref"]
    assert doc["cleanup"]["temp_removed"] is False
    assert doc["cleanup"]["workdir_kept"] is True
    assert doc["cleanup"]["staging_gc"] is not None
    # 落盘文件里也不含环境里的假令牌
    for p in work.rglob("*"):
        if p.is_file() and p.suffix in (".json", ".md", ".txt"):
            assert DUMMY_TOKEN not in p.read_text(encoding="utf-8",
                                                   errors="replace")
    # 同目录再跑一次：幂等（add 已存在、push 跳过、pull 已存在）
    r2 = _run("--tmp", str(work), "--size", "0.25", "--json")
    assert r2.returncode == 0, r2.stderr
    doc2 = json.loads(r2.stdout)
    assert doc2["ok"] is True
    assert doc2["pull"]["already"] is True


def test_demo_accepts_windows_and_posix_path_separators(tmp_path):
    work = tmp_path / "sep dir"
    mixed = str(work).replace("\\", "/")
    if os.name == "nt":
        mixed = mixed.replace("/", "\\", 1).replace("\\", "/")  # 混合分隔符
    r = _run("--tmp", mixed, "--size", "0.05", "--json")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["ok"] is True
    assert Path(doc["workdir"]) == work.resolve()
    assert (work / "downloads" / "synthetic-demo.bin").is_file()
    assert doc["handoff"]["download_cmd"].count("/") >= 1  # 命令用统一 / 分隔


def test_demo_param_errors_exit2_with_json(tmp_path):
    r = _run("--size", "0", "--json")
    assert r.returncode == 2
    doc = json.loads(r.stdout)
    assert doc["schema"] == "hive.artifact.demo/v1" and doc["ok"] is False
    assert "--size" in doc["error"]
    r2 = _run("--size", "999", "--json")
    assert r2.returncode == 2
    assert json.loads(r2.stdout)["ok"] is False
    # --tmp 指向一个已存在的普通文件 → exit 2
    f = tmp_path / "not-a-dir.txt"
    f.write_text("x", encoding="utf-8")
    r3 = _run("--tmp", str(f), "--json")
    assert r3.returncode == 2
    doc3 = json.loads(r3.stdout)
    assert doc3["ok"] is False and "--tmp" in doc3["error"]


def test_demo_human_output_prints_steps_handoff_and_cleanup():
    r = _run("--size", "0.1")
    assert r.returncode == 0, r.stderr
    out = r.stdout
    for kw in ("[hive.artifact.demo]", "[OK  ] add", "[OK  ] stage",
               "[OK  ] push", "[OK  ] pull", "[OK  ] verify",
               "handoff JSON", "hive.artifact.handoff/v1",
               "t-1641-dataset-synthetic-demo", "清理"):
        assert kw in out, kw
    assert DUMMY_TOKEN not in out + r.stderr

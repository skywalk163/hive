"""T-1609：工作区身份与体检 hive workspace status + .hive/workspace.json + doctor 提示。

钉住：
1. 空目录 → kind=unknown, clean=true, counts 全 0, hints 非空；
2. 有 tasks/results 且无 marker → 推断 kind=live, clean=false, counts 正确；
3. init --fresh 写 kind=seed（schema=hive.workspace/v1），随后 workspace status → seed/clean；
4. seed marker + 混入运行数据 → kind=seed 但 clean=false 且 hint 提示；
5. JSON 字段完整（schema/kind/clean/counts/hints/total_live/marker/root），人读输出含 kind/counts；
6. doctor 末尾追加 [Workspace] 摘要，且不改变原退出判定（OK 与 FAIL 两条路径都有）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HIVE = ROOT / "hive.py"
sys.path.insert(0, str(ROOT))
import hive_workspace  # noqa: E402


def _run(args, cwd=None):
    return subprocess.run(
        [sys.executable, str(HIVE), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _ws(tmp: Path) -> Path:
    ws = tmp / "ws"
    ws.mkdir()
    for name in ("hive.py", "hive_init.py", "hive_workspace.py"):
        shutil.copy2(ROOT / name, ws / name)
    for d in ("tasks", "results", "inbox", "discovery", "plans"):
        (ws / d).mkdir()
    return ws


def _status_json(ws: Path) -> dict:
    r = _run(["--dir", str(ws), "workspace", "status", "--json"])
    assert r.returncode == 0, r.stdout + r.stderr
    return json.loads(r.stdout)


def test_unknown_empty_workspace(tmp_path):
    ws = _ws(tmp_path)
    st = _status_json(ws)
    assert st["schema"] == "hive.workspace/v1"
    assert st["kind"] == "unknown"
    assert st["clean"] is True
    assert st["total_live"] == 0
    assert st["counts"]["tasks"] == 0 and st["counts"]["results"] == 0
    assert st["marker"] is None
    assert st["hints"] and "init" in st["hints"][0]


def test_live_inferred_without_marker(tmp_path):
    ws = _ws(tmp_path)
    (ws / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\n", encoding="utf-8")
    (ws / "tasks" / "_template.md").write_text("tpl\n", encoding="utf-8")
    (ws / "results" / "T-9999.json").write_text("{}", encoding="utf-8")
    (ws / "inbox" / "a").mkdir()
    (ws / "inbox" / "a" / "x.md").write_text("x", encoding="utf-8")
    st = _status_json(ws)
    assert st["kind"] == "live"
    assert st["clean"] is False
    assert st["counts"]["tasks"] == 1  # 模板不算
    assert st["counts"]["results"] == 1
    assert st["counts"]["inbox"] == 1
    assert st["total_live"] == 3
    assert any("live" in h for h in st["hints"])


def test_init_fresh_writes_seed_marker_and_status(tmp_path):
    ws = _ws(tmp_path)
    (ws / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\n", encoding="utf-8")
    r = _run(["--dir", str(ws), "init", "--fresh", "--force"])
    assert r.returncode == 0, r.stdout + r.stderr
    marker = json.loads((ws / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    assert marker["schema"] == "hive.workspace/v1"
    assert marker["kind"] == "seed"
    st = _status_json(ws)
    assert st["kind"] == "seed"
    assert st["clean"] is True
    assert st["total_live"] == 0
    assert st["marker"]["kind"] == "seed"


def test_seed_marker_with_live_data_not_clean(tmp_path):
    ws = _ws(tmp_path)
    hive_workspace.write_marker(ws, kind="seed", version="9.9.9")
    (ws / "tasks" / "T-1111.md").write_text("live", encoding="utf-8")
    st = _status_json(ws)
    assert st["kind"] == "seed"
    assert st["clean"] is False
    assert st["counts"]["tasks"] == 1
    assert any("--fresh --force" in h for h in st["hints"])


def test_human_output_and_marker_created_at_preserved(tmp_path):
    ws = _ws(tmp_path)
    m1 = hive_workspace.write_marker(ws, kind="seed", version="1.0.0")
    m2 = hive_workspace.write_marker(ws, kind="seed", version="1.0.0")
    assert m1["created_at"] == m2["created_at"]
    r = _run(["--dir", str(ws), "workspace", "status"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "kind: seed" in r.stdout
    assert "clean: true" in r.stdout
    assert "counts:" in r.stdout and "tasks=0" in r.stdout


def _init_coord_repo(tmp: Path) -> Path:
    bare = tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    ws = tmp / "coord"
    r = _run(["--dir", str(ws), "init", "--remote", str(bare)])
    assert r.returncode == 0, r.stdout + r.stderr
    return ws


def test_doctor_appends_workspace_summary_ok(tmp_path):
    ws = _init_coord_repo(tmp_path)
    r = _run(["--dir", str(ws), "doctor"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[ OK ]" in r.stdout
    assert "[Workspace] kind=unknown clean=true" in r.stdout
    # seed marker 后 doctor 仍然 OK，摘要变成 seed
    hive_workspace.write_marker(ws, kind="seed", version="0.17.00")
    r2 = _run(["--dir", str(ws), "doctor"])
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "[Workspace] kind=seed clean=true" in r2.stdout


def test_doctor_appends_workspace_summary_even_on_fail(tmp_path):
    ws = _init_coord_repo(tmp_path)
    # 构造一张 id 与文件名不一致的坏卡 → doctor 报错 rc=1，但仍追加 [Workspace]
    (ws / "tasks" / "T-0001.md").write_text(
        "---\nid: T-0002\ntitle: bad\nrepo: hive\nstate: ready\n---\nbody\n",
        encoding="utf-8")
    r = _run(["--dir", str(ws), "doctor"])
    assert r.returncode == 1
    assert "[FAIL]" in r.stdout
    assert "[Workspace]" in r.stdout
    assert "kind=live" in r.stdout or "kind=unknown" in r.stdout

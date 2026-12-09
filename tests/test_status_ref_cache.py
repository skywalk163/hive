"""T-0735 回归：`status` 的逐卡路径必须一次 git 进程都不起。

现场（2026-12-09，586 张热卡）：`hive status --json` 193s，`--profile` 里
rows=110s；逐卡读取阶段 52.5s 中有 48.9s 是 **69 次逐卡 `git show`**：

  * 45 次 `origin/status/hiveteam/T-06xx` —— `cmd_status` 预热写的是不带项目名的
    `origin/claim|status/<tid>`，而 `claim_info()/status_info()` 读的是
    `branch_ref(kind, tid, project)`，非 default 项目的卡 100% miss；
  * 23 次 `origin/main:results/<tid>.json` —— `result_info()` 第三层对
    「已 close、工作区没有 results/<tid>.json」的卡逐张 `git show`。

修复口径：预热 spec 按卡的项目命名空间生成；归档结果进同一次
`cat-file --batch`，第三层先查缓存，cache miss 才回退单读（行为不变）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hive  # noqa: E402
from hive import (  # noqa: E402
    archived_result_spec,
    status_prime_specs,
)

PROJECT = "hiveteam"


def _card(tid: str, state: str = "done", project: str = "") -> dict:
    return {"id": tid, "state": state, "project": project}


# -- 纯函数：spec 必须带项目命名空间 ---------------------------------------- #

def test_prime_specs_namespace_project_cards():
    specs = status_prime_specs({
        "T-9001": _card("T-9001", project=PROJECT),
        "T-9002": _card("T-9002"),
    })
    assert f"origin/claim/{PROJECT}/T-9001:claims/T-9001.json" in specs, specs
    assert f"origin/status/{PROJECT}/T-9001:status/T-9001.json" in specs, specs
    # default 项目仍是平路径（零迁移）
    assert "origin/claim/T-9002:claims/T-9002.json" in specs, specs
    assert "origin/status/T-9002:status/T-9002.json" in specs, specs
    # 不许再出现「把项目卡算成平路径」的那种 spec
    assert "origin/status/T-9001:status/T-9001.json" not in specs, specs


def test_prime_specs_res_kind_is_namespaced_too():
    specs = status_prime_specs({"T-9003": _card("T-9003", project=PROJECT)},
                               kinds=("res",))
    assert specs == [f"origin/res/{PROJECT}/T-9003:results/T-9003.json"], specs


def test_archived_result_spec_is_the_same_key_both_sides():
    assert archived_result_spec("T-9004") == "origin/main:results/T-9004.json"


# -- 归档结果进批量：result_info 第三层不再单起 git ------------------------- #

@pytest.fixture()
def hive_dir(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "T-9005.md").write_text(
        "---\nid: T-9005\ntitle: 归档结果卡\nstate: done\nrepo: hive\n---\n\n正文\n",
        encoding="utf-8")
    return tmp_path


def test_prime_includes_archived_result_and_result_info_hits_cache(hive_dir,
                                                                  monkeypatch):
    h = hive.Hive(hive_dir)
    seen: dict = {}

    def fake_batch(root, specs):
        seen["specs"] = list(specs)
        # 真实的 cat-file 批量会把「ref 不存在」也缓存成 None，这里照做，
        # 否则 res 那一层会被当成 miss 又退回逐卡读（测的就不是归档那层了）。
        return {"origin/res/T-9005:results/T-9005.json": None,
                archived_result_spec("T-9005"):
                json.dumps({"status": "done", "summary": "# 干完了"})}

    monkeypatch.setattr(hive, "read_ref_files_batch", fake_batch)

    def boom(*a, **kw):  # 任何逐卡 git 都算失败
        raise AssertionError(f"不该逐卡起 git：{a}")

    monkeypatch.setattr(hive, "read_ref_file", boom)

    assert h.prime_ref_cache({"T-9005": _card("T-9005", "done")}) is True
    assert archived_result_spec("T-9005") in seen["specs"], seen["specs"]

    res = h.result_info("T-9005")
    assert res == {"status": "done", "summary": "# 干完了"}, res


def test_prime_skips_archived_result_when_local_file_exists(hive_dir, monkeypatch):
    (hive_dir / "results").mkdir()
    (hive_dir / "results" / "T-9005.json").write_text('{"status": "done"}',
                                                     encoding="utf-8")
    seen: dict = {}

    def fake_batch(root, specs):
        seen["specs"] = list(specs)
        return {}

    monkeypatch.setattr(hive, "read_ref_files_batch", fake_batch)
    h = hive.Hive(hive_dir)
    h.prime_ref_cache({"T-9005": _card("T-9005", "done")})
    assert archived_result_spec("T-9005") not in seen["specs"], seen["specs"]


def test_prime_skips_archived_result_for_in_flight_card(hive_dir, monkeypatch):
    """非终态卡不该去 main 上找归档（main 上的那份是审计记录，不是本次结果）。"""
    seen: dict = {}

    def fake_batch(root, specs):
        seen["specs"] = list(specs)
        return {}

    monkeypatch.setattr(hive, "read_ref_files_batch", fake_batch)
    h = hive.Hive(hive_dir)
    h.prime_ref_cache({"T-9005": _card("T-9005", "assigned")})
    assert archived_result_spec("T-9005") not in seen["specs"], seen["specs"]


def test_batch_failure_falls_back_to_single_read(hive_dir, monkeypatch):
    """批量读失败：缓存空，逐层照旧 read_ref_file —— 数据不丢、只是慢。"""
    calls: list = []

    def fake_read(root, ref, path):
        calls.append((ref, path))
        return {"status": "done", "ref": ref}

    monkeypatch.setattr(hive, "read_ref_files_batch", lambda root, specs: {})
    monkeypatch.setattr(hive, "read_ref_file", fake_read)
    h = hive.Hive(hive_dir)
    assert h.prime_ref_cache({"T-9005": _card("T-9005", "done")}) is False
    assert h.result_info("T-9005") == {"status": "done", "ref": "origin/res/T-9005"}
    # 第一层（res）就回了数据，不该再多读；批量失败也不会丢数据
    assert calls == [("origin/res/T-9005", "results/T-9005.json")], calls

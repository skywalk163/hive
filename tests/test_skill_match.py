# -*- coding: utf-8 -*-
"""T-0821 验收：技能注册表读取、能力匹配、派单线索、结果记录。

只测 hive 侧这三件事：读 manifest、needs → capabilities 精确匹配、把技能线索
带进派单原因与结果记录。技能本体执行归 hiveteam 的 runtime/skill_runner.py。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive  # noqa: E402


def _write_skill(root: Path, sid: str, caps, version="0.1.0", owner="skywalk"):
    d = root / sid
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"# {sid}\n", encoding="utf-8")
    manifest = {
        "id": sid, "version": version, "capabilities": list(caps),
        "inputs": {"type": "object", "properties": {}},
        "outputs": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        "required_tools": ["python3"], "safety": {"network": False},
        "owner": owner, "files_sha256": {"SKILL.md": "0" * 64},
        "evidence": {"verify": ["python3 -m pytest -q tests/"]},
    }
    (d / "skill.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    return d


class _Repo:
    """替身：只提供 resolve_repos()，够 skills_dir_of() 用。"""

    def __init__(self, path: Path):
        self._path = path

    def resolve_repos(self):
        return {"hiveteam": {"path": str(self._path), "status": "ok"}}


@pytest.fixture()
def skills(tmp_path):
    repo = tmp_path / "hiveteam"
    root = repo / "skills"
    root.mkdir(parents=True)
    _write_skill(root, "contract-event-check", ["contract"])
    _write_skill(root, "dashboard-release-check", ["release", "dashboard"])
    return repo, root


def test_load_and_hash(skills):
    _, root = skills
    got = {s["id"]: s for s in hive.load_skills(root)}
    assert set(got) == {"contract-event-check", "dashboard-release-check"}
    assert len(got["contract-event-check"]["_hash"]) == 12
    # 改 manifest 一个字节，指纹必须变（否则「换版本」无法追溯）
    before = got["contract-event-check"]["_hash"]
    mf = root / "contract-event-check" / "skill.json"
    mf.write_text(mf.read_text(encoding="utf-8").replace("0.1.0", "0.1.1"),
                  encoding="utf-8")
    after = {s["id"]: s for s in hive.load_skills(root)}["contract-event-check"]["_hash"]
    assert before != after


def test_broken_manifest_does_not_kill_list(skills):
    _, root = skills
    (root / "broken").mkdir()
    (root / "broken" / "skill.json").write_text("{ not json", encoding="utf-8")
    rows = {s["id"]: s for s in hive.load_skills(root)}
    assert "broken" in rows and rows["broken"]["error"]
    # 好的技能照旧能读出来
    assert "contract-event-check" in rows and not rows["contract-event-check"].get("error")


def test_match_is_exact_not_fuzzy(skills):
    _, root = skills
    rows = hive.load_skills(root)
    matched, unmatched = hive.skill_match(["contract", "release"], rows)
    assert set(matched) == {"contract", "release"}
    assert matched["contract"]["id"] == "contract-event-check"
    # 名字相近不算匹配：contract-check 不能顶 contract
    matched2, unmatched2 = hive.skill_match(["contract-check", "unknown-ability"], rows)
    assert matched2 == {}
    assert set(unmatched2) == {"contract-check", "unknown-ability"}


def test_skills_dir_missing_is_none(tmp_path):
    assert hive.skills_dir_of(_Repo(tmp_path / "nope")) is None
    assert hive.load_skills(None) == []


def test_hint_names_skill_when_capability_unclaimed(skills):
    repo, _ = skills
    hint = hive.skill_hint_for(_Repo(repo), ["contract"])
    assert "contract-event-check" in hint
    assert "hash=" in hint
    # 没有技能认领的能力不该硬造线索
    assert hive.skill_hint_for(_Repo(repo), ["python"]) == ""


def test_skill_record_shape(skills):
    _, root = skills
    s = hive.load_skills(root)[0]
    rec = hive.skill_record(s)
    assert set(rec) == {"id", "version", "hash"}
    assert rec["hash"] == s["_hash"]

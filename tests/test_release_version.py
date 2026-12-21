"""发布版本一致性守卫（T-1158）。

把「VERSION / CHANGELOG 顶部正式版本 / release.json」三处钉成一个口径：
改了版本号却忘了同步任何一处，这里立刻红。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive  # noqa: E402


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def _release() -> dict:
    return json.loads((ROOT / "release.json").read_text(encoding="utf-8"))


def _latest_section() -> tuple[str, str]:
    """返回 (最新版本号, 该段正文)。只看 CHANGELOG 顶部第一个 `## ` 段。"""
    text = _changelog()
    m = re.search(r"^##\s+(\d+\.\d+\.\d+)", text, re.MULTILINE)
    assert m, "CHANGELOG.md 里找不到正式版本标题（## X.Y.Z）"
    rest = text[m.start():]
    nxt = re.search(r"^##\s+", rest[m.end(0) - m.start():], re.MULTILINE)
    body = rest[:nxt.start()] if nxt else rest
    return m.group(1), body


def test_version_matches_latest_changelog_heading():
    latest, _body = _latest_section()
    assert hive.VERSION == latest, (
        f"hive.py VERSION={hive.VERSION} 与 CHANGELOG 最新正式版本 {latest} 不一致")
    assert _changelog().lstrip().startswith("# Changelog"), "CHANGELOG 顶部标题被破坏"


def test_release_json_version_matches_version():
    rel = _release()
    assert rel.get("version") == hive.VERSION, (
        f"release.json version={rel.get('version')!r} != hive.VERSION={hive.VERSION}")
    assert rel.get("commit"), "release.json 缺 commit"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}",
                        str(rel.get("published_at") or "")), \
        f"release.json published_at 不是 ISO 时间：{rel.get('published_at')!r}"
    assert rel.get("published_by"), "release.json 缺 published_by"
    assert rel.get("notes"), "release.json 缺 notes"
    # 辩论版本门不降级（T-0817 落地的最低版本）
    assert rel.get("debate_min_version") == "0.16.11"


def test_latest_changelog_section_has_key_entries():
    latest, body = _latest_section()
    assert latest == "0.17.00", f"CHANGELOG 最新正式版本应为 0.17.00，实际 {latest}"
    for needle in ("T-0890", "T-1060", "T-1063", "T-0817"):
        assert needle in body, f"0.17.00 段缺少 {needle}（防回退）"
    for section in ("### Added", "### Changed", "### Fixed", "### Docs"):
        assert section in body, f"0.17.00 段缺少分组 {section}"
    assert "未发布" not in body.splitlines()[0], "最新正式版本标题不得仍写成未发布"


def test_parse_and_compare_versions():
    assert hive.parse_version("0.17.00") == (0, 17, 0)
    assert hive.parse_version(hive.VERSION) == (0, 17, 0)
    assert hive.compare_versions("0.17.00", "0.16.11") == 1
    assert hive.compare_versions("0.17.00", "0.16.11") > 0
    assert hive.compare_versions("0.16.11", "0.17.00") == -1


def test_cluster_version_follows_hive_version():
    import hive_cluster
    assert hive_cluster.CLUSTER_VERSION == hive.VERSION, (
        f"CLUSTER_VERSION={hive_cluster.CLUSTER_VERSION} 未跟随 hive.VERSION={hive.VERSION}")

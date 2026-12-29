"""T-1394 FDE 门禁 CI workflow 静态判据。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "fde-check.yml"
CROSS = ROOT / ".github" / "workflows" / "cross-platform.yml"

REQUIRED_TESTS = [
    "tests/test_T1376_fde_templates.py",
    "tests/test_T1377_fde_fields.py",
    "tests/test_T1378_discovery_gate.py",
    "tests/test_T1379_fde_check.py",
    "tests/test_T1385_fde_examples.py",
    "tests/test_T1386_discovery_cli.py",
    "tests/test_T1387_discovery_sign.py",
    "tests/test_T1388_fde_check_sign.py",
    "tests/test_T1389_plan_change.py",
    "tests/test_T1390_task_from_discovery.py",
    "tests/test_T1391_fde_check_content.py",
    "tests/test_T1392_doctor_fde.py",
    "tests/test_T1393_fde_digest.py",
    "tests/test_T1394_fde_ci_workflow.py",
    "tests/test_T1395_template_v2.py",
]


def _text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_workflow_exists_and_base_shape():
    assert WORKFLOW.is_file(), "缺少 .github/workflows/fde-check.yml"
    text = _text(WORKFLOW)
    assert "push" in text and "pull_request" in text
    assert "ubuntu" in text
    assert "actions/setup-python" in text
    assert "continue-on-error" not in text


def test_workflow_runs_fde_check_strict():
    text = _text(WORKFLOW)
    assert "python scripts/fde_check.py --dir . --strict" in text


def test_workflow_runs_all_fde_tests():
    text = _text(WORKFLOW)
    for name in REQUIRED_TESTS:
        assert name in text, f"workflow 缺少测试 {name}"


def test_workflow_does_not_swallow_errors():
    text = _text(WORKFLOW).lower()
    for bad in ("continue-on-error", "|| true", "|| :", "|| exit 0"):
        assert bad not in text, f"workflow 不得含绕过写法: {bad}"


def test_python_version_matches_cross_platform():
    def versions(path: Path) -> list[str]:
        return re.findall(r"python-version:\s*['\"]?([^'\"\s]+)",
                          _text(path))
    ours = versions(WORKFLOW)
    theirs = versions(CROSS)
    assert ours, "fde-check.yml 未设置 python-version"
    assert theirs, "cross-platform.yml 未找到 python-version"
    assert set(ours) == set(theirs), (ours, theirs)
    assert ours[0] == theirs[0]


def test_required_tests_exist_in_repo_after_t1394():
    # 本卡新增自身后，清单中除本卡文件外的测试都应已存在
    for name in REQUIRED_TESTS:
        if name == "tests/test_T1394_fde_ci_workflow.py":
            continue
        assert (ROOT / name).is_file(), f"清单里的测试文件不存在：{name}"

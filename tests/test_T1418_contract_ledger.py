"""T-1418 签约台账判据：hive contract list/show/new/status + fde.contract/v1 + 校验函数。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_contract  # noqa: E402


def _new(world, group="g1", check=True, **over):
    args = {
        "customer": "客户A", "contract_no": "HT-2026-001",
        "scope": "交付一页看板", "start": "2026-12-01",
        "end": "2027-03-31", "deliverables": ["看板", "周报"],
        "status": "draft",
    }
    args.update(over)
    cmd = ["contract", "new", group, "--customer", args["customer"],
           "--contract-no", args["contract_no"], "--scope", args["scope"],
           "--start", args["start"], "--end", args["end"]]
    if args["deliverables"]:
        cmd += ["--deliverables", *args["deliverables"]]
    if args["status"]:
        cmd += ["--status", args["status"]]
    return world.hive(*cmd, check=check)


def test_new_list_show_status_full_flow(world):
    p = _new(world)
    assert p.returncode == 0, p.stdout + p.stderr
    path = world.hive1 / "contracts" / "g1.json"
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema"] == "fde.contract/v1"
    assert data["series"] == "g1"
    assert data["customer"] == "客户A"
    assert data["contract_no"] == "HT-2026-001"
    assert data["scope"] == "交付一页看板"
    assert data["start"] == "2026-12-01" and data["end"] == "2027-03-31"
    assert data["status"] == "draft"
    assert data["deliverables"] == ["看板", "周报"]

    from conftest import sh
    log = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%s"]).stdout
    assert "contract: new g1" in log

    # list
    rows = world.hive_json("contract", "list")
    assert isinstance(rows, list) and len(rows) == 1
    assert rows[0]["series"] == "g1" and rows[0]["customer"] == "客户A"
    pl = world.hive("contract", "list")
    assert "g1" in pl.stdout and "客户A" in pl.stdout and "HT-2026-001" in pl.stdout

    # show
    detail = world.hive_json("contract", "show", "g1")
    assert detail == data
    ps = world.hive("contract", "show", "g1")
    assert ps.returncode == 0 and "交付一页看板" in ps.stdout
    assert "draft" in ps.stdout

    # status
    pst = world.hive("contract", "status", "g1", "active")
    assert pst.returncode == 0, pst.stdout + pst.stderr
    data2 = json.loads(path.read_text(encoding="utf-8"))
    assert data2["status"] == "active"
    assert data2["customer"] == "客户A"
    log2 = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%s"]).stdout
    assert "contract: status g1 -> active" in log2


def test_duplicate_new_rejected_without_modifying(world):
    _new(world)
    path = world.hive1 / "contracts" / "g1.json"
    before = path.read_bytes()
    r = _new(world, check=False, customer="客户B", contract_no="HT-2")
    assert r.returncode != 0
    assert "已存在" in (r.stdout + r.stderr)
    assert path.read_bytes() == before


def test_invalid_dates_status_and_fields_rejected(world):
    bad_cases = [
        {"start": "2026-13-01"},
        {"start": "2026-1-1"},
        {"start": "2027-01-01", "end": "2026-12-01"},
        {"status": "archived"},
        {"customer": ""},
        {"contract_no": " "},
        {"scope": ""},
    ]
    for i, over in enumerate(bad_cases):
        r = _new(world, group=f"bad{i}", check=False, **over)
        assert r.returncode != 0, over
        assert not (world.hive1 / "contracts" / f"bad{i}.json").exists(), over

    r = _new(world, group="Bad_Group!", check=False)
    assert r.returncode != 0 and "非法组名" in (r.stdout + r.stderr)

    _new(world)
    r2 = world.hive("contract", "status", "g1", "archived", check=False)
    assert r2.returncode != 0
    data = json.loads((world.hive1 / "contracts" / "g1.json").read_text(encoding="utf-8"))
    assert data["status"] == "draft"


def test_show_missing_group_fails(world):
    r = world.hive("contract", "show", "nope", check=False)
    assert r.returncode != 0
    assert "没有合同台账" in (r.stdout + r.stderr)


def test_contract_issues_and_validate_helpers(world):
    _new(world)
    root = world.hive1
    assert hive_contract.contract_issues(root) == []
    assert hive_contract.validate_contract_file(root / "contracts" / "g1.json") == []

    # schema / series / date / status 非法
    (root / "contracts" / "bad-schema.json").write_bytes(json.dumps({
        "schema": "fde.contract/v0", "series": "bad-schema",
        "customer": "c", "contract_no": "n", "scope": "s",
        "start": "2026-12-01", "end": "2026-12-31", "status": "draft",
        "deliverables": [],
    }, ensure_ascii=False).encode("utf-8"))
    (root / "contracts" / "bad-date.json").write_bytes(json.dumps({
        "schema": "fde.contract/v1", "series": "bad-date",
        "customer": "c", "contract_no": "n", "scope": "s",
        "start": "2026-02-30", "end": "2026-03-01", "status": "active",
        "deliverables": [],
    }, ensure_ascii=False).encode("utf-8"))
    (root / "contracts" / "not-json.json").write_bytes(b"{broken")
    issues = hive_contract.contract_issues(root)
    assert issues and all(i["level"] == "ERROR" for i in issues)
    assert all(i["code"] == "contract_invalid" for i in issues)
    assert all(set(i) >= {"level", "code", "message"} for i in issues)
    assert any("bad-date" in i["message"] for i in issues)
    assert any("not-json" in i["message"] for i in issues)

    path = root / "contracts" / "bad-mismatch.json"
    path.write_bytes(json.dumps({
        "schema": "fde.contract/v1", "series": "other",
        "customer": "c", "contract_no": "n", "scope": "s",
        "start": "2026-12-01", "end": "2026-12-31", "status": "draft",
        "deliverables": [],
    }, ensure_ascii=False).encode("utf-8"))
    single = hive_contract.validate_contract_file(path)
    assert single and single[0]["code"] == "contract_invalid"
    assert "series" in single[0]["message"]
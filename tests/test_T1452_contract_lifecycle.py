"""T-1452 合同生命周期：hive contract renew / end / expiring。"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_contract  # noqa: E402


def _new(world, group="g1", check=True, **over):
    args = {
        "customer": "客户A", "contract_no": "HT-2026-001",
        "scope": "交付一页看板", "start": "2020-01-01",
        "end": "2030-12-31", "deliverables": ["看板", "周报"],
        "status": "active",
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


def _path(world, group="g1") -> Path:
    return world.hive1 / "contracts" / f"{group}.json"


def _data(world, group="g1") -> dict:
    return json.loads(_path(world, group).read_text(encoding="utf-8"))


def _day(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).strftime("%Y-%m-%d")


def _git_log(world) -> str:
    from conftest import sh
    return sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%s"]).stdout


def test_renew_success_history_and_commit(world):
    _new(world, end="2027-03-31")
    r = world.hive("contract", "renew", "g1", "--end", "2027-06-30")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2027-03-31 -> 2027-06-30" in r.stdout
    data = _data(world)
    assert data["schema"] == "fde.contract/v1"
    assert data["end"] == "2027-06-30"
    assert data["status"] == "active"
    assert data["deliverables"] == ["看板", "周报"]
    assert isinstance(data["history"], list) and len(data["history"]) == 1
    h = data["history"][0]
    assert h["action"] == "renew"
    assert h["old_end"] == "2027-03-31" and h["new_end"] == "2027-06-30"
    datetime.fromisoformat(h["at"])
    assert "contract: renew g1" in _git_log(world)
    assert hive_contract.contract_issues(world.hive1) == []

    # 既有 list/show 兼容
    show = world.hive_json("contract", "show", "g1")
    assert show["end"] == "2027-06-30" and show["history"] == data["history"]
    rows = world.hive_json("contract", "list")
    assert rows[0]["series"] == "g1" and rows[0]["end"] == "2027-06-30"

    # 第二次续签在 history 上追加
    r2 = world.hive("contract", "renew", "g1", "--end", "2027-12-31")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    data2 = _data(world)
    assert data2["end"] == "2027-12-31"
    assert [x["new_end"] for x in data2["history"]] == ["2027-06-30", "2027-12-31"]
    assert [x["old_end"] for x in data2["history"]] == ["2027-03-31", "2027-06-30"]


def test_renew_rejects_illegal_end_and_non_active(world):
    _new(world, end="2027-03-31")
    before = _path(world).read_bytes()
    bad_ends = ["2027-03-31", "2027-01-01", "2026-01-01", "2027/06/30",
                "2027-02-30", "2026-12-31"]
    for bad in bad_ends:
        r = world.hive("contract", "renew", "g1", "--end", bad, check=False)
        assert r.returncode != 0, bad
        assert _path(world).read_bytes() == before, bad

    # draft 不能续签
    _new(world, group="draft-g", status="draft", end="2027-03-31")
    d_before = _path(world, "draft-g").read_bytes()
    r_draft = world.hive("contract", "renew", "draft-g", "--end", "2027-06-30",
                         check=False)
    assert r_draft.returncode != 0 and "active" in (r_draft.stdout + r_draft.stderr)
    assert _path(world, "draft-g").read_bytes() == d_before

    # ended 不能续签
    _new(world, group="ended-g", status="active", end="2027-03-31")
    world.hive("contract", "end", "ended-g")
    e_before = _path(world, "ended-g").read_bytes()
    r_ended = world.hive("contract", "renew", "ended-g", "--end", "2027-06-30",
                         check=False)
    assert r_ended.returncode != 0
    assert _path(world, "ended-g").read_bytes() == e_before

    # 不存在的合同
    r_missing = world.hive("contract", "renew", "nope", "--end", "2027-06-30",
                           check=False)
    assert r_missing.returncode != 0


def test_renew_dry_run_does_not_write_or_commit(world):
    _new(world, end="2027-03-31")
    before = _path(world).read_bytes()
    log_before = _git_log(world)
    r = world.hive("contract", "renew", "g1", "--end", "2027-06-30", "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "dry-run" in r.stdout and "2027-03-31 -> 2027-06-30" in r.stdout
    assert _path(world).read_bytes() == before
    assert _git_log(world) == log_before


def test_end_success_and_repeat_rejected(world):
    _new(world, group="g1", status="active", end="2030-12-31")
    r = world.hive("contract", "end", "g1")
    assert r.returncode == 0, r.stdout + r.stderr
    data = _data(world)
    assert data["status"] == "ended"
    assert data.get("ended_at")
    datetime.fromisoformat(data["ended_at"])
    assert data["customer"] == "客户A" and data["end"] == "2030-12-31"
    assert "contract: end g1" in _git_log(world)
    assert hive_contract.contract_issues(world.hive1) == []

    # 已 ended 再 end：报错非零且不改文件（非幂等）
    before = _path(world).read_bytes()
    r2 = world.hive("contract", "end", "g1", check=False)
    assert r2.returncode != 0
    assert "已结束" in (r2.stdout + r2.stderr)
    assert _path(world).read_bytes() == before

    # draft 也可以 end
    _new(world, group="g2", status="draft")
    r3 = world.hive("contract", "end", "g2")
    assert r3.returncode == 0
    assert _data(world, "g2")["status"] == "ended"
    assert _data(world, "g2").get("ended_at")

    # 不存在
    r4 = world.hive("contract", "end", "nope", check=False)
    assert r4.returncode != 0


def test_expiring_filter_json_and_text(world):
    _new(world, group="expired", end=_day(-5), customer="客户过期",
         contract_no="HT-EXP")
    _new(world, group="soon", end=_day(10), customer="客户近期",
         contract_no="HT-SOON")
    _new(world, group="edge30", end=_day(30), customer="客户边界",
         contract_no="HT-EDGE")
    _new(world, group="far31", end=_day(31), customer="客户远期",
         contract_no="HT-FAR")
    _new(world, group="draft-g", status="draft", end=_day(5))
    _new(world, group="ended-g", status="active", end=_day(5))
    world.hive("contract", "end", "ended-g")

    r = world.hive("contract", "expiring", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    rows = json.loads(r.stdout)
    assert [x["series"] for x in rows] == ["expired", "soon", "edge30"]
    assert [x["days_left"] for x in rows] == [-5, 10, 30]
    for x in rows:
        assert set(x) == {"series", "customer", "contract_no", "end", "days_left"}
        assert isinstance(x["days_left"], int)
    assert rows[0] == {"series": "expired", "customer": "客户过期",
                       "contract_no": "HT-EXP", "end": _day(-5), "days_left": -5}
    assert rows[1]["customer"] == "客户近期" and rows[1]["contract_no"] == "HT-SOON"

    # 文本模式
    pt = world.hive("contract", "expiring")
    assert pt.returncode == 0
    assert "expired" in pt.stdout and "soon" in pt.stdout and "edge30" in pt.stdout
    assert "far31" not in pt.stdout and "draft-g" not in pt.stdout

    # --within 过滤
    r5 = world.hive("contract", "expiring", "--within", "5", "--json")
    rows5 = json.loads(r5.stdout)
    assert [x["series"] for x in rows5] == ["expired"]
    r0 = world.hive("contract", "expiring", "--within", "0", "--json")
    assert [x["series"] for x in json.loads(r0.stdout)] == ["expired"]
    r10 = world.hive("contract", "expiring", "--within", "10", "--json")
    assert [x["series"] for x in json.loads(r10.stdout)] == ["expired", "soon"]

    # 负 within 报错
    rn = world.hive("contract", "expiring", "--within", "-1", check=False)
    assert rn.returncode != 0


def test_expiring_empty_state(world):
    r = world.hive("contract", "expiring", "--json")
    assert r.returncode == 0
    assert json.loads(r.stdout) == []
    pt = world.hive("contract", "expiring")
    assert pt.returncode == 0 and "没有" in pt.stdout

    _new(world, group="far", end=_day(90))
    r2 = world.hive("contract", "expiring", "--json")
    assert r2.returncode == 0 and json.loads(r2.stdout) == []


def test_expiring_skips_bad_contracts(world):
    _new(world, group="good", end=_day(3))
    cdir = world.hive1 / "contracts"
    (cdir / "broken.json").write_bytes(b"{not json")
    (cdir / "bad-date.json").write_bytes(json.dumps({
        "schema": "fde.contract/v1", "series": "bad-date",
        "customer": "c", "contract_no": "n", "scope": "s",
        "start": "2020-01-01", "end": "2026-02-30", "status": "active",
        "deliverables": [],
    }, ensure_ascii=False).encode("utf-8"))
    (cdir / "bad-schema.json").write_bytes(json.dumps({
        "schema": "fde.contract/v0", "series": "bad-schema",
        "customer": "c", "contract_no": "n", "scope": "s",
        "start": "2020-01-01", "end": _day(2), "status": "active",
        "deliverables": [],
    }, ensure_ascii=False).encode("utf-8"))
    (cdir / "Bad_Name.json").write_bytes(b"{}")

    r = world.hive("contract", "expiring", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    rows = json.loads(r.stdout)
    assert [x["series"] for x in rows] == ["good"]
    assert rows[0]["days_left"] == 3


def test_existing_contract_commands_regression(world):
    p = _new(world, group="g1", status="draft")
    assert p.returncode == 0
    assert _data(world)["status"] == "draft"
    st = world.hive("contract", "status", "g1", "active")
    assert st.returncode == 0 and _data(world)["status"] == "active"
    assert world.hive_json("contract", "show", "g1")["status"] == "active"
    assert world.hive_json("contract", "list")[0]["series"] == "g1"
    assert hive_contract.contract_issues(world.hive1) == []
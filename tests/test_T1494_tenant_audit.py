"""T-1494 判据：hive tenant audit（fde.tenant.audit/v1）四类问题 + 全绿。"""

from __future__ import annotations

import json

SCHEMA = "fde.tenant.audit/v1"


def _disc(world, group):
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{group}.md").write_bytes(f"# Discovery：{group}\n".encode("utf-8"))


def _tenant(world, name, series, display="租户"):
    tdir = world.hive1 / "tenants"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / f"{name}.json").write_bytes(json.dumps({
        "schema": "fde.tenant/v1", "tenant": name, "name": display,
        "series": series, "status": "active",
    }, ensure_ascii=False, indent=2).encode("utf-8"))


def _audit(world, *args, check=False):
    return world.hive("tenant", "audit", *args, check=check)


def _types(data):
    return {i["type"] for i in data["issues"]}


def test_no_tenants_dir_returns_ok(world):
    p = _audit(world, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d == {"schema": SCHEMA, "ok": True, "issues": []}


def test_clean_fixture_ok(world):
    _disc(world, "g1")
    _disc(world, "g2")
    _tenant(world, "t1", ["g1", "g2"])
    p = _audit(world, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == SCHEMA and d["ok"] is True and d["issues"] == []
    pt = _audit(world)
    assert pt.returncode == 0 and "通过" in pt.stdout


def test_orphan_series(world):
    _disc(world, "g1")
    _disc(world, "orphan-g")
    _tenant(world, "t1", ["g1"])
    p = _audit(world, "--json")
    assert p.returncode == 1
    d = json.loads(p.stdout)
    assert d["ok"] is False
    orphans = [i for i in d["issues"] if i["type"] == "orphan_series"]
    assert len(orphans) == 1
    assert orphans[0]["series"] == "orphan-g"
    assert {"type", "tenant", "series", "detail"} <= set(orphans[0])


def test_unknown_series(world):
    _disc(world, "g1")
    _tenant(world, "t1", ["g1", "ghost"])
    p = _audit(world, "--json")
    assert p.returncode == 1
    d = json.loads(p.stdout)
    unk = [i for i in d["issues"] if i["type"] == "unknown_series"]
    assert len(unk) == 1
    assert unk[0]["tenant"] == "t1" and unk[0]["series"] == "ghost"


def test_multi_tenant_conflict_and_empty_tenant(world):
    _disc(world, "g1")
    _tenant(world, "t1", ["g1"])
    _tenant(world, "t2", ["g1"])
    _tenant(world, "t3", [])
    p = _audit(world, "--json")
    assert p.returncode == 1
    d = json.loads(p.stdout)
    types = _types(d)
    assert "multi_tenant_conflict" in types
    conflict = [i for i in d["issues"] if i["type"] == "multi_tenant_conflict"]
    assert conflict[0]["series"] == "g1"
    assert "t1" in conflict[0]["tenant"] and "t2" in conflict[0]["tenant"]
    assert "empty_tenant" in types
    empty = [i for i in d["issues"] if i["type"] == "empty_tenant"]
    assert empty[0]["tenant"] == "t3"
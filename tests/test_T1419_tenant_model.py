"""T-1419 多租户模型判据：hive tenant list/show/new/check + fde.tenant/v1 + tenancy_issues。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_tenant  # noqa: E402


def test_new_list_show_and_dedupe_series(world):
    p = world.hive("tenant", "new", "t1", "--name", "客户A",
                   "--series", "fde-v02", "fde-v03", "fde-v02")
    assert p.returncode == 0, p.stdout + p.stderr
    path = world.hive1 / "tenants" / "t1.json"
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema"] == "fde.tenant/v1"
    assert data["tenant"] == "t1"
    assert data["name"] == "客户A"
    assert data["series"] == ["fde-v02", "fde-v03"]
    assert data["status"] == "active"

    from conftest import sh
    log = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%s"]).stdout
    assert "tenant: new t1" in log

    rows = world.hive_json("tenant", "list")
    assert len(rows) == 1 and rows[0]["tenant"] == "t1"
    pl = world.hive("tenant", "list")
    assert "t1" in pl.stdout and "客户A" in pl.stdout

    detail = world.hive_json("tenant", "show", "t1")
    assert detail == data
    ps = world.hive("tenant", "show", "t1")
    assert ps.returncode == 0 and "fde-v03" in ps.stdout

    # 重复建档报错不覆盖
    p2 = world.hive("tenant", "new", "t1", "--name", "别人",
                    "--series", "other", check=False)
    assert p2.returncode != 0 and "已存在" in (p2.stdout + p2.stderr)
    assert json.loads(path.read_text(encoding="utf-8"))["name"] == "客户A"


def test_show_missing_tenant_fails(world):
    r = world.hive("tenant", "show", "nope", check=False)
    assert r.returncode != 0
    assert "没有租户档案" in (r.stdout + r.stderr)


def test_check_conflict_and_clean(world):
    world.hive("tenant", "new", "t1", "--name", "客户A",
               "--series", "fde-v02", "fde-v03")
    world.hive("tenant", "new", "t2", "--name", "客户B", "--series", "fde-v03")
    r = world.hive("tenant", "check", check=False)
    assert r.returncode == 1
    assert "tenant_conflict" in r.stdout and "fde-v03" in r.stdout

    rj = world.hive("tenant", "check", "--json", check=False)
    assert rj.returncode == 1
    data = json.loads(rj.stdout)
    assert data["ok"] is False and data["errors"] >= 1
    codes = {i["code"] for i in data["issues"]}
    assert "tenant_conflict" in codes
    assert all(set(i) >= {"level", "code", "message"} for i in data["issues"])

    # 去掉冲突源后通过
    (world.hive1 / "tenants" / "t2.json").unlink()
    p0 = world.hive("tenant", "check")
    assert p0.returncode == 0, p0.stdout + p0.stderr
    assert "通过" in p0.stdout
    j0 = world.hive_json("tenant", "check")
    assert j0["ok"] is True and j0["issues"] == []


def test_check_invalid_schema_mismatch_and_fields(world):
    tdir = world.hive1 / "tenants"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "bad-schema.json").write_bytes(json.dumps({
        "schema": "fde.tenant/v0", "tenant": "bad-schema", "name": "坏",
        "series": ["s1"], "status": "active",
    }, ensure_ascii=False).encode("utf-8"))
    (tdir / "mismatch.json").write_bytes(json.dumps({
        "schema": "fde.tenant/v1", "tenant": "other-name", "name": "错位",
        "series": ["s2"], "status": "active",
    }, ensure_ascii=False).encode("utf-8"))
    (tdir / "bad-fields.json").write_bytes(json.dumps({
        "schema": "fde.tenant/v1", "tenant": "bad-fields", "name": "",
        "series": [], "status": "zzz",
    }, ensure_ascii=False).encode("utf-8"))
    (tdir / "dup-series.json").write_bytes(json.dumps({
        "schema": "fde.tenant/v1", "tenant": "dup-series", "name": "重复",
        "series": ["s3", "s3"], "status": "active",
    }, ensure_ascii=False).encode("utf-8"))
    (tdir / "broken.json").write_bytes(b"{bad")

    rj = world.hive("tenant", "check", "--json", check=False)
    assert rj.returncode == 1
    data = json.loads(rj.stdout)
    codes = {i["code"] for i in data["issues"]}
    assert "tenant_invalid" in codes
    msgs = " ".join(i["message"] for i in data["issues"])
    assert "bad-schema" in msgs and "mismatch" in msgs
    assert "bad-fields" in msgs and "dup-series" in msgs
    assert "broken" in msgs

    # 直接调 API 校验字段
    issues = hive_tenant.tenancy_issues(world.hive1)
    assert any(i["code"] == "tenant_invalid" for i in issues)
    assert all(i["level"] == "ERROR" for i in issues)
    errs = hive_tenant.validate_tenant_data({
        "schema": "fde.tenant/v1", "tenant": "x", "name": "X",
        "series": ["Bad Slug!"], "status": "active",
    }, "x")
    assert any("series" in e for e in errs)


def test_new_rejects_bad_slug_and_empty_series(world):
    r = world.hive("tenant", "new", "Bad_Tenant!", "--name", "X",
                   "--series", "s1", check=False)
    assert r.returncode != 0 and "非法" in (r.stdout + r.stderr)
    r2 = world.hive("tenant", "new", "ok-name", "--name", "X",
                    "--series", "Bad Slug!", check=False)
    assert r2.returncode != 0
    r3 = world.hive("tenant", "new", "ok-name", "--name", "X", check=False)
    assert r3.returncode != 0
    assert not (world.hive1 / "tenants" / "ok-name.json").exists()
"""T-1453 租户维护与按租户看板：hive tenant assign/remove + hive status --tenant。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_tenant  # noqa: E402

CARD = """---
id: {tid}
title: {title}
repo: light
base: main
state: ready
owner: null
agent: null
priority: P1
needs: []
paths: []
verify: []
depends_on: []
{series_line}---
# {title}
"""


def _card(world, tid, series=None, title=None):
    p = world.hive1 / "tasks" / f"{tid}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    sline = f"series: {series}\n" if series else ""
    p.write_bytes(CARD.format(
        tid=tid, title=title or f"卡 {tid}", series_line=sline).encode("utf-8"))
    return p


def _tenant_path(world, t) -> Path:
    return world.hive1 / "tenants" / f"{t}.json"


def _tenant_data(world, t) -> dict:
    return json.loads(_tenant_path(world, t).read_text(encoding="utf-8"))


def _git_log(world) -> str:
    from conftest import sh
    return sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%H %s"]).stdout


def test_assign_success_conflict_rollback_and_idempotent(world):
    world.hive("tenant", "new", "t1", "--name", "客户A", "--series", "s1")
    world.hive("tenant", "new", "t2", "--name", "客户B", "--series", "s2")

    # assign：新增 s3（重复参数去重），已在本租户的 s1 跳过
    p = world.hive("tenant", "assign", "t1", "s1", "s3", "s3")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "s3" in p.stdout and "新增" in p.stdout
    data = _tenant_data(world, "t1")
    assert data["schema"] == "fde.tenant/v1"
    assert data["series"] == ["s1", "s3"]
    assert "tenant: assign t1" in _git_log(world)
    assert hive_tenant.tenancy_issues(world.hive1) == []

    # 幂等：再次 assign 已存在的 series → 不写盘、不新增提交
    before = _tenant_path(world, "t1").read_bytes()
    log_before = _git_log(world)
    p2 = world.hive("tenant", "assign", "t1", "s3")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    assert "新增 无" in p2.stdout
    assert _tenant_path(world, "t1").read_bytes() == before
    assert _git_log(world) == log_before

    # 冲突：s2 属于 t2 → 整体报 tenant_conflict，文件不动（s4 也不落盘）
    p3 = world.hive("tenant", "assign", "t1", "s4", "s2", check=False)
    assert p3.returncode != 0
    msg = p3.stdout + p3.stderr
    assert "tenant_conflict" in msg and "s2" in msg and "t2" in msg
    assert _tenant_path(world, "t1").read_bytes() == before
    assert _git_log(world) == log_before
    assert "s4" not in _tenant_data(world, "t1")["series"]

    # 未知租户 / 非法 series slug / 空列表
    p4 = world.hive("tenant", "assign", "nope", "s9", check=False)
    assert p4.returncode != 0 and "没有租户档案" in (p4.stdout + p4.stderr)
    p5 = world.hive("tenant", "assign", "t1", "Bad Slug!", check=False)
    assert p5.returncode != 0
    assert _tenant_path(world, "t1").read_bytes() == before
    p6 = world.hive("tenant", "assign", "t1", check=False)
    assert p6.returncode != 0

    # 目标租户档案 schema 非法 → 拒绝
    bad = _tenant_path(world, "t2")
    bad_data = json.loads(bad.read_text(encoding="utf-8"))
    bad_data["schema"] = "fde.tenant/v0"
    bad.write_bytes(json.dumps(bad_data, ensure_ascii=False).encode("utf-8"))
    p7 = world.hive("tenant", "assign", "t2", "s7", check=False)
    assert p7.returncode != 0
    assert json.loads(bad.read_text(encoding="utf-8"))["series"] == ["s2"]


def test_remove_success_skip_and_empty_rejected(world):
    world.hive("tenant", "new", "t1", "--name", "客户A",
               "--series", "s1", "s2", "s3")
    p = world.hive("tenant", "remove", "t1", "s2", "s9")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "移除" in p.stdout
    assert _tenant_data(world, "t1")["series"] == ["s1", "s3"]
    assert "tenant: remove t1" in _git_log(world)

    # 移除不存在的 series：跳过并说明，不写盘不提交
    before = _tenant_path(world, "t1").read_bytes()
    log_before = _git_log(world)
    p2 = world.hive("tenant", "remove", "t1", "s2")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    assert "跳过" in p2.stdout and "s2" in p2.stdout
    assert _tenant_path(world, "t1").read_bytes() == before
    assert _git_log(world) == log_before

    # 删空拒绝：s1+s3 全删 → 报错且文件不动
    p3 = world.hive("tenant", "remove", "t1", "s1", "s3", check=False)
    assert p3.returncode != 0
    msg = p3.stdout + p3.stderr
    assert "不能移除" in msg and "为空" in msg
    assert _tenant_path(world, "t1").read_bytes() == before

    # 单删最后一个也拒绝
    p4 = world.hive("tenant", "remove", "t1", "s1", "s3", check=False)
    assert p4.returncode != 0
    # 删到只剩一个成功，再删最后一个仍拒绝
    p5 = world.hive("tenant", "remove", "t1", "s3")
    assert p5.returncode == 0
    assert _tenant_data(world, "t1")["series"] == ["s1"]
    p6 = world.hive("tenant", "remove", "t1", "s1", check=False)
    assert p6.returncode != 0
    assert _tenant_data(world, "t1")["series"] == ["s1"]

    # 未知租户 / 非法 slug
    assert world.hive("tenant", "remove", "nope", "s1", check=False).returncode != 0
    assert world.hive("tenant", "remove", "t1", "Bad!", check=False).returncode != 0


def test_status_tenant_filter_unknown_and_regression(world):
    world.hive("tenant", "new", "t1", "--name", "租户一",
               "--series", "alpha", "beta")
    world.hive("tenant", "new", "t2", "--name", "租户二", "--series", "gamma")
    world.hive("tenant", "new", "t3", "--name", "空租户", "--series", "empty-s")
    _card(world, "T-9001", series="alpha", title="阿尔法卡")
    _card(world, "T-9002", series="beta", title="贝塔卡")
    _card(world, "T-9003", series="gamma", title="伽马卡")
    _card(world, "T-9004", title="无系列卡")

    # t1 只看 alpha/beta
    r = world.hive("status", "--tenant", "t1", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    rows = json.loads(r.stdout)
    assert isinstance(rows, list)
    assert sorted(x["id"] for x in rows) == ["T-9001", "T-9002"]
    row = next(x for x in rows if x["id"] == "T-9001")
    # 行结构与现状一致（仍含标准字段）
    for key in ("id", "state", "owner", "stage", "title", "repo", "priority",
                "verify", "result", "series"):
        assert key in row, key
    assert row["title"] == "阿尔法卡" and row["series"] == "alpha"

    # 文本模式
    pt = world.hive("status", "--tenant", "t1")
    assert pt.returncode == 0
    assert "T-9001" in pt.stdout and "T-9002" in pt.stdout
    assert "T-9003" not in pt.stdout and "T-9004" not in pt.stdout

    # t2 只看 gamma
    r2 = world.hive("status", "--tenant", "t2", "--json")
    assert [x["id"] for x in json.loads(r2.stdout)] == ["T-9003"]

    # 有 series 但无卡 → 空数组 exit 0
    r3 = world.hive("status", "--tenant", "t3", "--json")
    assert r3.returncode == 0 and json.loads(r3.stdout) == []

    # 未知租户 → 报错非零
    ru = world.hive("status", "--tenant", "nope", "--json", check=False)
    assert ru.returncode != 0
    assert "没有租户档案" in (ru.stdout + ru.stderr)

    # 不带 --tenant 回归：仍输出全部卡、顶层是数组、结构不变
    rall = world.hive("status", "--json")
    assert rall.returncode == 0, rall.stdout + rall.stderr
    all_rows = json.loads(rall.stdout)
    assert sorted(x["id"] for x in all_rows) == ["T-9001", "T-9002", "T-9003", "T-9004"]
    # 过滤行与未过滤同 id 行结构一致（同键集合）
    all_row = next(x for x in all_rows if x["id"] == "T-9001")
    assert set(all_row) == set(row)
    for key in ("id", "state", "stage", "title", "repo", "priority",
                "owner", "verify", "result", "series", "series_role"):
        assert all_row[key] == row[key], key


def test_tenant_show_card_counts_and_json_compat(world):
    world.hive("tenant", "new", "t1", "--name", "客户A", "--series", "s1", "s2")
    _card(world, "T-9101", series="s1")
    _card(world, "T-9102", series="s1")
    _card(world, "T-9103", series="s2")
    _card(world, "T-9104", series="other")
    _card(world, "T-9105")

    raw = _tenant_data(world, "t1")
    pj = world.hive("tenant", "show", "t1", "--json")
    assert pj.returncode == 0
    assert json.loads(pj.stdout) == raw  # --json 兼容：仍是档案对象本身

    pt = world.hive("tenant", "show", "t1")
    assert pt.returncode == 0, pt.stdout + pt.stderr
    assert "各 series 卡数" in pt.stdout
    assert "s1=2" in pt.stdout and "s2=1" in pt.stdout and "合计 3 张" in pt.stdout
    assert "other" not in pt.stdout

    direct = hive_tenant.tenant_card_counts(world.hive1, raw)
    assert direct == {"series": [{"series": "s1", "cards": 2},
                                 {"series": "s2", "cards": 1}], "total": 3}
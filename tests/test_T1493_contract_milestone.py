"""T-1493 判据：合同里程碑 milestone add/list/done + contract show 进度。"""

from __future__ import annotations

import json

GROUP = "g-m1"


def _new(world, group=GROUP, status="active"):
    p = world.hive(
        "contract", "new", group, "--customer", "客户A", "--contract-no", "HT-001",
        "--scope", "演示交付", "--start", "2026-12-01", "--end", "2027-03-31",
        "--deliverables", "周报", "简报", "--status", status)
    assert p.returncode == 0, p.stdout + p.stderr


def test_milestone_add_list_done_and_show_progress(world):
    _new(world)

    # 旧合同无 milestones：list 空、show 0/0
    ls0 = world.hive("contract", "milestone", "list", GROUP, "--json")
    assert ls0.returncode == 0, ls0.stdout + ls0.stderr
    assert json.loads(ls0.stdout) == []
    show0 = world.hive("contract", "show", GROUP)
    assert "里程碑：0/0" in show0.stdout

    # add 两条
    a1 = world.hive("contract", "milestone", "add", GROUP,
                    "--name", "需求确认", "--due", "2026-12-31", "--json")
    assert a1.returncode == 0, a1.stdout + a1.stderr
    d1 = json.loads(a1.stdout)
    assert d1["milestone"] == {"name": "需求确认", "due": "2026-12-31",
                               "done": False}
    assert d1["count"] == 1

    past = world.hive("contract", "milestone", "add", GROUP,
                      "--name", "验收交付", "--due", "2020-01-01")
    assert past.returncode == 0, past.stdout + past.stderr

    # 重名报错
    dup = world.hive("contract", "milestone", "add", GROUP,
                     "--name", "需求确认", "--due", "2027-01-15", check=False)
    assert dup.returncode != 0
    assert "重复" in (dup.stdout + dup.stderr)

    # list 标注过期
    rows = json.loads(world.hive("contract", "milestone", "list", GROUP,
                                 "--json").stdout)
    assert [r["name"] for r in rows] == ["需求确认", "验收交付"]
    assert rows[1]["overdue"] is True and rows[0]["overdue"] is False
    assert rows[0]["done"] is False

    # done
    dn = world.hive("contract", "milestone", "done", GROUP,
                    "--name", "需求确认", "--json")
    assert dn.returncode == 0, dn.stdout + dn.stderr
    dd = json.loads(dn.stdout)
    assert dd["done"] is True and dd["done_at"]
    rows2 = json.loads(world.hive("contract", "milestone", "list", GROUP,
                                  "--json").stdout)
    assert rows2[0]["done"] is True and rows2[0]["overdue"] is False
    assert rows2[0]["done_at"] == dd["done_at"]

    # show 进度
    show = world.hive("contract", "show", GROUP)
    assert "里程碑：1/2" in show.stdout
    assert "[x] 需求确认" in show.stdout and "[ ] 验收交付" in show.stdout

    # done 不存在的里程碑报错
    bad = world.hive("contract", "milestone", "done", GROUP,
                     "--name", "不存在", check=False)
    assert bad.returncode != 0

    # 落盘结构
    data = json.loads((world.hive1 / "contracts" / f"{GROUP}.json")
                      .read_text(encoding="utf-8"))
    assert [m["name"] for m in data["milestones"]] == ["需求确认", "验收交付"]
    assert data["milestones"][0]["done"] is True


def test_milestone_on_missing_or_ended_contract_rejected(world):
    r = world.hive("contract", "milestone", "add", "no-such",
                   "--name", "x", "--due", "2026-12-31", check=False)
    assert r.returncode != 0

    _new(world, group="g-m2", status="active")
    assert world.hive("contract", "milestone", "add", "g-m2", "--name", "m1",
                      "--due", "2026-12-31").returncode == 0
    assert world.hive("contract", "end", "g-m2").returncode == 0
    add_ended = world.hive("contract", "milestone", "add", "g-m2", "--name", "m2",
                           "--due", "2027-01-15", check=False)
    assert add_ended.returncode != 0
    done_ended = world.hive("contract", "milestone", "done", "g-m2",
                            "--name", "m1", check=False)
    assert done_ended.returncode != 0
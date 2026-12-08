"""T-0706：`status --json` 557 卡要 57~66s，需要秒级快路径。

现场（2026-12-08，T-0676 做只读聚合 API 时测）：`hive status --json` 65.8s /
71.3s，关掉 autosync 仍 57.1s / 57.9s；`--summary` 26.3s 但缺 sync_health/series，
不能替代。看板只好自己做 TTL 缓存 + 冷启动落盘。

本文件锁住：
1. `--fast` 命中上次快照，秒级返回并带 `cache.age_s`；
2. 快照过期时要标 `stale`，且不许拿旧数据冒充新数据；
3. 没有快照时退回完整扫描，结果与完整路径一致，并把快照写下来；
4. `--profile` 打阶段耗时；
5. 默认 `status --json` 仍是数组（老看板 Array.isArray 兼容）。
"""

from __future__ import annotations

import json

import hive
from hive import read_status_cache, status_cache_path, status_cache_ttl


def _run(world, *args, **kw):
    env = {"HIVE_STATUS_NO_REFRESH": "1", **(kw.pop("env", None) or {})}
    return world.hive(*args, env=env, **kw)


def test_fast_hits_cache_and_reports_age(world):
    for i in range(3):
        world.add_task(f"T-9{i:03d}", title=f"卡{i}")
    full = json.loads(_run(world, "status", "--json").stdout)
    assert isinstance(full, list) and len(full) == 3, "默认仍是数组"

    cached = json.loads(_run(world, "status", "--json", "--fast").stdout)
    assert isinstance(cached, dict)
    assert [r["id"] for r in cached["tasks"]] == [r["id"] for r in full]
    meta = cached["cache"]
    assert meta["age_s"] >= 0 and meta["stale"] is False
    assert meta["count"] == 3


def test_fast_without_cache_falls_back_and_writes(world):
    world.add_task("T-9001", title="只有一张")
    path = status_cache_path(world.hive1)
    assert not path.exists(), "造数：起点不该有快照"

    out = json.loads(_run(world, "status", "--json", "--fast").stdout)
    assert [r["id"] for r in out["tasks"]] == ["T-9001"]
    assert path.exists(), "--fast 无快照时应退回完整扫描并落盘"

    payload, meta = read_status_cache(world.hive1)
    assert payload["tasks"] and meta["age_s"] >= 0


def test_fast_marks_stale_snapshot(world):
    world.add_task("T-9002", title="过期快照")
    _run(world, "status", "--json")
    path = status_cache_path(world.hive1)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["built_epoch"] = raw["built_epoch"] - 10 * status_cache_ttl()
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    out = json.loads(_run(world, "status", "--json", "--fast").stdout)
    assert out["cache"]["stale"] is True
    assert out["cache"]["age_s"] > status_cache_ttl()
    # 过期也照旧返回内容，但必须标注 —— 不许静默返回旧数据
    assert [r["id"] for r in out["tasks"]] == ["T-9002"]


def test_fast_survives_broken_cache(world):
    world.add_task("T-9003", title="坏缓存")
    path = status_cache_path(world.hive1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{截断的 json", encoding="utf-8")
    out = json.loads(_run(world, "status", "--json", "--fast").stdout)
    assert [r["id"] for r in out["tasks"]] == ["T-9003"]


def test_profile_prints_stage_timings(world):
    world.add_task("T-9004", title="看耗时")
    p = _run(world, "status", "--json", "--profile")
    err = p.stderr
    assert "[profile]" in err
    for key in ("cards+sync=", "rows=", "render=", "total="):
        assert key in err, f"缺少阶段字段 {key}：{err}"


def test_default_json_stays_array(world):
    world.add_task("T-9005", title="兼容")
    out = json.loads(_run(world, "status", "--json").stdout)
    assert isinstance(out, list)


def test_cache_file_lives_under_hive_dir(world):
    assert status_cache_path(world.hive1).parent.name == ".hive"

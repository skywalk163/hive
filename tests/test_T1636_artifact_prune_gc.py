"""T-1636：artifact prune / gc 清理与缓存 GC。

钉住的口径：
1. prune 默认 dry-run：只列过期/超龄候选，不改任何指针文件；--apply 才把命中
   指针 state 标记为 expired（写 expired_at/expire_reason），不删记录、不删
   远端引用/本地文件；已是 expired 的跳过（already_expired）；
2. prune 缺省按 expires_at 过期规则；--keep-days N 选 created_at 早于 N 天前；
   未过期/新鲜指针保留；
3. gc 只清 .staging 下带 hive.artifact.staging/v1 标记且超龄的 .part/.meta.json，
   fresh 的保留，非本工具标记文件不动（记 skipped_untracked）；
4. gc 清缓存目录（hive.openi.cache/v1）中 sha256 不在任何指针里的条目，
   被指针引用的保留，无 meta 的杂文件不动；
5. gc 拒绝清理仓库根（含 .git）与协调仓根（含 tasks/+artifacts/），目录不存在报错。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "artifact_relay.py"


def _env():
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HIVE_OPENI") and not k.startswith("OPENI_")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


def _run(root: Path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_env())


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "T-1636.md").write_text("---\nid: T-1636\n---\n",
                                               encoding="utf-8")
    (root / "artifacts").mkdir()
    return root


def _add(root: Path, name: str, data: bytes, *extra):
    f = root.parent / f"{name}.bin"
    f.write_bytes(data)
    r = _run(root, "add", str(f), "--task", "T-1636", "--kind", "dataset",
             "--name", name, "--json", *extra)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["pointer"], f


def _ptr_path(root: Path, aid: str) -> Path:
    return root / "artifacts" / f"{aid}.json"


def _read(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def _write(p: Path, data: dict):
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")


def test_prune_dry_run_then_apply_marks_expired_keeps_record(tmp_path):
    root = _make_root(tmp_path)
    pa, fa = _add(root, "expired-one", b"aaa" * 10, "--expire-days", "2")
    pb, fb = _add(root, "fresh-one", b"bbb" * 10)
    # 模拟 A 已过期且已 uploaded 到 OpenI
    da = _read(_ptr_path(root, pa["id"]))
    da["expires_at"] = "2020-01-01T00:00:00+08:00"
    da["state"] = "uploaded"
    da["backend"] = "openi"
    da["remote_ref"] = "openi://dataset/u/p/expired-one.bin"
    _write(_ptr_path(root, pa["id"]), da)
    before_a = _ptr_path(root, pa["id"]).read_bytes()
    before_b = _ptr_path(root, pb["id"]).read_bytes()
    # dry-run（默认）：只列候选，不改文件
    r = _run(root, "prune", "--expired", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["schema"] == "hive.artifact.prune/v1"
    assert out["mode"] == "dry-run"
    assert [c["id"] for c in out["candidates"]] == [pa["id"]]
    assert out["candidates"][0]["reasons"] == ["expired"]
    assert out["marked"] == [] and out["changed"] == 0
    assert _ptr_path(root, pa["id"]).read_bytes() == before_a
    # --apply：A 标记 expired（保留记录与远端引用），本地文件不删；B 不动
    r2 = _run(root, "prune", "--expired", "--apply", "--json")
    assert r2.returncode == 0, r2.stderr
    out2 = json.loads(r2.stdout)
    assert out2["mode"] == "apply" and out2["changed"] == 1
    assert out2["marked"] == [pa["id"]]
    now_a = _read(_ptr_path(root, pa["id"]))
    assert now_a["state"] == "expired"
    assert now_a["expired_at"] and now_a["expire_reason"] == "expired"
    assert now_a["remote_ref"] == da["remote_ref"]  # 不删远端引用
    assert now_a["sha256"] == da["sha256"] and now_a["size"] == da["size"]
    assert fa.is_file()  # 本地文件不删
    assert _ptr_path(root, pb["id"]).read_bytes() == before_b  # B 未过期不动
    # 再跑一次：A 已是 expired → skipped，不再重复标记
    r3 = _run(root, "prune", "--expired", "--apply", "--json")
    out3 = json.loads(r3.stdout)
    assert out3["changed"] == 0
    assert {"id": pa["id"], "reason": "already_expired"} in out3["skipped"]


def test_prune_keep_days_and_default_rule(tmp_path):
    root = _make_root(tmp_path)
    old, _ = _add(root, "old-one", b"old" * 10)
    fresh, _ = _add(root, "fresh-one", b"new" * 10)
    d = _read(_ptr_path(root, old["id"]))
    d["created_at"] = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(
        timespec="seconds")
    _write(_ptr_path(root, old["id"]), d)
    # 缺省规则（expired）：两者都未设过期 → 都不命中
    r = _run(root, "prune", "--apply", "--json")
    assert json.loads(r.stdout)["changed"] == 0
    # --keep-days 7：只命中 10 天前的 old，fresh 保留
    r2 = _run(root, "prune", "--keep-days", "7", "--apply", "--json")
    out2 = json.loads(r2.stdout)
    assert [c["id"] for c in out2["candidates"]] == [old["id"]]
    assert out2["candidates"][0]["reasons"] == ["older_than_keep_days"]
    assert out2["candidates"][0]["age_days"] >= 9
    assert _read(_ptr_path(root, old["id"]))["state"] == "expired"
    assert _read(_ptr_path(root, fresh["id"]))["state"] == "local"
    # --dry-run 与 --apply 同给 → 参数错误
    r3 = _run(root, "prune", "--dry-run", "--apply")
    assert r3.returncode == 2


def _make_staging_file(path: Path, key: str, age_days: float):
    path.mkdir(parents=True, exist_ok=True)
    part = path / f"{key}.part"
    meta = path / f"{key}.meta.json"
    part.write_bytes(b"p" * 1000)
    meta.write_text(json.dumps({
        "schema": "hive.artifact.staging/v1", "id": key, "source": "x",
        "sha256": "a" * 64, "size": 1000, "chunk_size": 512,
        "bytes_written": 1000, "resumed_from": 0,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }), encoding="utf-8")
    t = time.time() - age_days * 86400
    os.utime(part, (t, t))
    os.utime(meta, (t, t))
    return part, meta


def test_gc_staging_dry_run_apply_and_untracked_protection(tmp_path):
    root = _make_root(tmp_path)
    work = tmp_path / "transfer"
    st = work / ".staging"
    old_part, old_meta = _make_staging_file(st, "t-1636-dataset-old", 10)
    new_part, new_meta = _make_staging_file(st, "t-1636-dataset-new", 0)
    notes = st / "notes.txt"
    notes.write_text("user file, not ours", encoding="utf-8")
    lonely = st / "lonely.part"
    lonely.write_bytes(b"no meta marker")
    t_old = time.time() - 10 * 86400
    os.utime(notes, (t_old, t_old))
    os.utime(lonely, (t_old, t_old))
    # dry-run：只列超龄且有标记的旧条目，不删
    r = _run(root, "gc", "--dir", str(work), "--max-age-days", "7", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["schema"] == "hive.artifact.gc/v1" and out["mode"] == "dry-run"
    assert len(out["candidates"]) == 1
    c = out["candidates"][0]
    assert c["kind"] == "staging" and c["key"] == "t-1636-dataset-old"
    assert sorted(c["paths"]) == [
        ".staging/t-1636-dataset-old.meta.json",
        ".staging/t-1636-dataset-old.part"]
    assert out["removed"] == [] and out["removed_count"] == 0
    assert old_part.is_file() and old_meta.is_file()
    # --apply：旧条目删除；新条目与非本工具文件保留
    r2 = _run(root, "gc", "--dir", str(work), "--max-age-days", "7",
              "--apply", "--json")
    assert r2.returncode == 0, r2.stderr
    out2 = json.loads(r2.stdout)
    assert out2["mode"] == "apply" and out2["removed_count"] == 1
    assert out2["freed_bytes"] == 2000 or out2["freed_bytes"] >= 1000
    assert not old_part.exists() and not old_meta.exists()
    assert new_part.is_file() and new_meta.is_file()
    assert notes.is_file() and lonely.is_file()
    assert ".staging/notes.txt" in out2["skipped_untracked"]
    assert ".staging/lonely.part" in out2["skipped_untracked"]
    assert out2["kept"] == 1


def _make_cache_entry(cache_dir: Path, key: str, payload: bytes, ref: str):
    cache_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(payload).hexdigest()
    bin_p = cache_dir / f"{key}.bin"
    meta_p = cache_dir / f"{key}.meta.json"
    bin_p.write_bytes(payload)
    meta_p.write_text(json.dumps({
        "schema": "hive.openi.cache/v1", "key": key, "backend": "openi",
        "remote_ref": ref, "sha256": sha, "size": len(payload),
        "created_at": "2026-01-01T00:00:00+00:00",
        "last_used_at": "2026-01-01T00:00:00+00:00",
        "last_verified_at": "2026-01-01T00:00:00+00:00",
    }), encoding="utf-8")
    return bin_p, meta_p, sha


def test_gc_cache_only_unreferenced_entries_removed(tmp_path):
    root = _make_root(tmp_path)
    referenced, f = _add(root, "referenced", b"ref-payload" * 50)
    cache_dir = tmp_path / "openi_cache"
    k1 = "1" * 32
    k2 = "2" * 32
    ref_bin, ref_meta, sha1 = _make_cache_entry(
        cache_dir, k1, b"ref-payload" * 50, "openi://dataset/u/p/referenced.bin")
    assert sha1 == referenced["sha256"]
    un_bin, un_meta, _sha2 = _make_cache_entry(
        cache_dir, k2, b"unreferenced-payload", "openi://dataset/u/p/gone.bin")
    foreign = cache_dir / "random.bin"
    foreign.write_bytes(b"not our file")
    readme = cache_dir / "readme.txt"
    readme.write_text("hello", encoding="utf-8")
    # dry-run：只命中无引用的 k2
    r = _run(root, "gc", "--dir", str(cache_dir), "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert [c["key"] for c in out["candidates"]] == [k2]
    assert out["candidates"][0]["kind"] == "cache"
    assert out["candidates"][0]["reason"] == "unreferenced_by_pointers"
    assert out["removed_count"] == 0
    assert un_bin.is_file() and ref_bin.is_file()
    # apply：无引用的删，被指针引用的保留，杂文件不动
    r2 = _run(root, "gc", "--dir", str(cache_dir), "--apply", "--json")
    out2 = json.loads(r2.stdout)
    assert out2["removed_count"] == 1
    assert not un_bin.exists() and not un_meta.exists()
    assert ref_bin.is_file() and ref_meta.is_file()
    assert foreign.is_file() and readme.is_file()
    assert "random.bin" in out2["skipped_untracked"]
    assert out2["kept"] == 1


def test_gc_refuses_repo_roots_and_bad_dirs(tmp_path):
    root = _make_root(tmp_path)
    # 1) 含 .git 的仓库根：拒绝（exit 2），不删任何东西
    repo = tmp_path / "some-repo"
    (repo / ".git").mkdir(parents=True)
    victim = repo / ".staging" / "v.part"
    victim.parent.mkdir(parents=True)
    victim.write_bytes(b"x")
    t_old = time.time() - 30 * 86400
    os.utime(victim, (t_old, t_old))
    r = _run(root, "gc", "--dir", str(repo), "--apply")
    assert r.returncode == 2
    assert "拒绝清理仓库" in r.stderr
    assert victim.is_file()
    # 2) 协调仓根（tasks/ + artifacts/）：拒绝
    r2 = _run(root, "gc", "--dir", str(root), "--apply")
    assert r2.returncode == 2
    assert "拒绝清理协调仓" in r2.stderr
    # 3) 目录不存在 → exit 2
    r3 = _run(root, "gc", "--dir", str(tmp_path / "nope"))
    assert r3.returncode == 2
    # 4) --dry-run 与 --apply 同给 → exit 2
    d = tmp_path / "empty-dir"
    d.mkdir()
    r4 = _run(root, "gc", "--dir", str(d), "--dry-run", "--apply")
    assert r4.returncode == 2
    # 5) 空目录：无候选，成功
    r5 = _run(root, "gc", "--dir", str(d), "--json")
    assert r5.returncode == 0
    assert json.loads(r5.stdout)["candidates"] == []

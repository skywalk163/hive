#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大文件中转端到端演练脚本（T-1641，无需真实 OpenI 凭据）。

用合成数据（缺省 1 MiB）+ 本地 fake OpenI 后端，以真实 CLI 调用跑通
    add → stage → push → pull → verify
全链路，产出交接 JSON（hive.artifact.handoff/v1）与清理结果，帮助团队在
没有启智令牌的环境里验证分片 / 校验 / 状态迁移 / 交接口径。

用法：
    python scripts/artifact_relay_demo.py [--tmp DIR] [--size MB] [--json]

    --tmp DIR   工作目录（缺省在系统临时目录新建，结束后自动删除；
                显式给出时保留现场，只清理 .staging 临时件）
    --size MB   合成文件大小（MiB，可为小数，缺省 1.0；上限 256）
    --json      输出完整演练结果 JSON（schema hive.artifact.demo/v1）

输出（--json，schema hive.artifact.demo/v1）：
    {schema, ok, size_bytes, sha256, workdir, steps:[{step,ok,detail}],
     handoff:{...hive.artifact.handoff/v1...}, pull:{...}, cleanup:{...}}

退出码：0 成功 / 1 链路中有步骤失败 / 2 参数错误。
安全：演练继承环境时会剥掉所有 OPENI_* / HIVE_OPENI* 变量，绝不使用或输出
真实凭据；输出中不出现任何令牌。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEMO_SCHEMA = "hive.artifact.demo/v1"
DEFAULT_SIZE_MB = 1.0
MAX_SIZE_MB = 256.0
DEFAULT_CHUNK = 256 * 1024
SEED = 20261230

HERE = Path(__file__).resolve().parent
RELAY = HERE / "artifact_relay.py"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _demo_env(store: Path) -> dict:
    """演练专用子进程环境：剥掉全部真实 OpenI 变量，只留 fake 后端。"""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("OPENI_") and not k.startswith("HIVE_OPENI")}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["HIVE_OPENI_BACKEND"] = "fake"
    env["HIVE_OPENI_FAKE_STORE"] = str(store)
    env["HIVE_OPENI_CACHE"] = "off"
    env.pop("HIVE_ARTIFACT_ROOT", None)
    return env


def _run_relay(root: Path, env: dict, *args):
    """跑一次 artifact_relay.py CLI，返回 (rc, json|None, stderr)。"""
    cmd = [sys.executable, str(RELAY), "--root", str(root), *args]
    cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                        errors="replace", env=env)
    data = None
    if cp.stdout.strip():
        try:
            data = json.loads(cp.stdout)
        except ValueError:
            data = None
    return cp.returncode, data, (cp.stderr or "").strip(), (cp.stdout or "").strip()


def _make_synthetic(path: Path, size_bytes: int) -> None:
    rng = random.Random(SEED)
    try:
        payload = rng.randbytes(size_bytes)
    except AttributeError:  # pragma: no cover - Python 3.8 兼容
        payload = bytes(rng.getrandbits(8) for _ in range(size_bytes))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def run_demo(tmp_dir: str = "", size_mb: float = DEFAULT_SIZE_MB,
             chunk_size: int = DEFAULT_CHUNK) -> dict:
    """执行全链路演练，返回 hive.artifact.demo/v1 结果 dict。"""
    size_mb = float(size_mb)
    if not (0 < size_mb <= MAX_SIZE_MB):
        raise ValueError(f"--size 必须在 (0, {MAX_SIZE_MB:g}] MiB 内：{size_mb}")
    size_bytes = int(round(size_mb * 1024 * 1024))
    if size_bytes <= 0:
        raise ValueError(f"--size 太小，得到 0 字节：{size_mb}")

    auto_tmp = not str(tmp_dir or "").strip()
    if auto_tmp:
        workdir = Path(tempfile.mkdtemp(prefix="hive-artifact-demo-"))
    else:
        workdir = Path(tmp_dir).expanduser().resolve()
        if workdir.exists() and not workdir.is_dir():
            raise ValueError(f"--tmp 不是目录：{tmp_dir}")
        workdir.mkdir(parents=True, exist_ok=True)
    workdir_s = str(workdir)
    coord = workdir / "coord"
    tasks = coord / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / "T-1641.md").write_text(
        "---\nid: T-1641\ntitle: demo\n---\n", encoding="utf-8")
    (coord / "artifacts").mkdir(exist_ok=True)
    staging = workdir / "staging"
    downloads = workdir / "downloads"
    store = workdir / "store"
    env = _demo_env(store)

    data_file = workdir / "input" / "synthetic-demo.bin"
    _make_synthetic(data_file, size_bytes)
    sha = hashlib.sha256(data_file.read_bytes()).hexdigest()

    steps = []
    doc = {
        "schema": DEMO_SCHEMA, "ok": False, "size_mb": size_mb,
        "size_bytes": size_bytes, "sha256": sha, "workdir": workdir_s,
        "steps": steps, "handoff": None, "pull": None, "cleanup": None,
    }

    def _fail(step: str, msg: str, rc: int = 1) -> dict:
        steps.append({"step": step, "ok": False, "detail": msg})
        doc["error"] = f"{step}: {msg}"
        _cleanup(doc, workdir, staging, auto_tmp, env, coord)
        return doc

    # ---- 1) add ----
    rc, out, err, raw = _run_relay(
        coord, env, "add", str(data_file), "--task", "T-1641",
        "--kind", "dataset", "--name", "synthetic-demo", "--json")
    if rc != 0 or not isinstance(out, dict):
        return _fail("add", err or raw or f"exit {rc}", rc or 1)
    ptr = out["pointer"]
    aid = ptr["id"]
    steps.append({"step": "add", "ok": True,
                  "detail": {"artifact_id": aid,
                             "pointer": out.get("pointer_path")}})

    # ---- 2) stage（本地分片，带断点元数据）----
    rc, out, err, raw = _run_relay(
        coord, env, "stage", aid, "--dest", str(staging),
        "--chunk-size", str(chunk_size), "--json")
    if rc != 0 or not isinstance(out, dict) or not out.get("verified"):
        return _fail("stage", err or raw or f"exit {rc}", rc or 1)
    steps.append({"step": "stage", "ok": True,
                  "detail": {"dest": out.get("dest"),
                             "chunks": out.get("chunks"),
                             "chunk_size": out.get("chunk_size"),
                             "resumed_from": out.get("resumed_from")}})

    # ---- 3) push（fake OpenI）----
    rc, out, err, raw = _run_relay(
        coord, env, "push", aid, "--backend", "openi",
        "--dataset-name", "demo/datasets", "--json")
    if rc != 0 or not isinstance(out, dict) or out.get("state") != "uploaded":
        return _fail("push", err or raw or f"exit {rc}", rc or 1)
    steps.append({"step": "push", "ok": True,
                  "detail": {"remote_ref": out.get("remote_ref"),
                             "remote_name": out.get("remote_name")}})

    # ---- 4) pull（从 fake OpenI 拉回并复核）----
    rc, out, err, raw = _run_relay(
        coord, env, "pull", aid, "--dest", str(downloads),
        "--backend", "openi", "--json")
    if rc != 0 or not isinstance(out, dict) or not out.get("verified"):
        return _fail("pull", err or raw or f"exit {rc}", rc or 1)
    pulled = Path(str(out.get("path") or ""))
    pulled_sha = hashlib.sha256(pulled.read_bytes()).hexdigest() \
        if pulled.is_file() else ""
    if pulled_sha != sha:
        return _fail("pull", f"拉回文件 sha 不一致：{pulled_sha[:16]}… != {sha[:16]}…")
    doc["pull"] = out
    steps.append({"step": "pull", "ok": True,
                  "detail": {"path": out.get("path"), "bytes": out.get("bytes"),
                             "verified": out.get("verified")}})

    # ---- 5) verify（指针 schema + 本地文件 sha256/size + state）----
    rc, out, err, raw = _run_relay(coord, env, "verify", aid, "--json")
    if rc != 0 or not isinstance(out, dict) or not out.get("ok"):
        return _fail("verify", err or raw or f"exit {rc}", rc or 1)
    steps.append({"step": "verify", "ok": True,
                  "detail": {"checked": out.get("checked"),
                             "failed": out.get("failed")}})

    # ---- 交接 JSON（hive.artifact.handoff/v1）----
    import artifact_relay as ar  # noqa: E402 - 与 CLI 同目录
    ptr_now = ar.load_pointer(coord, aid)
    handoff = ar._handoff_doc(
        ptr_now, backend_name="openi", remote_ref=ptr_now.get("remote_ref"),
        remote_name=ptr_now.get("remote_name"),
        api_base="file://" + str(store), status="uploaded",
        steps=[{"step": s["step"], "ok": s["ok"],
                "detail": f"{s['detail']}"} for s in steps],
        staging_dir=staging, dry_run=False)
    doc["handoff"] = handoff
    doc["ok"] = True

    # ---- 清理 ----
    _cleanup(doc, workdir, staging, auto_tmp, env, coord)
    return doc


def _cleanup(doc: dict, workdir: Path, staging: Path, auto_tmp: bool,
             env: dict, coord: Path) -> None:
    """清理结果：先 gc staging（.staging 临时件），自动临时目录则整体删除。"""
    gc_doc = None
    if staging.is_dir():
        rc, out, _err, _raw = _run_relay(
            coord, env, "gc", "--dir", str(staging), "--max-age-days", "0",
            "--apply", "--json")
        if rc == 0 and isinstance(out, dict):
            gc_doc = {
                "removed_count": out.get("removed_count"),
                "candidates": len(out.get("candidates") or []),
                "kept": out.get("kept"),
                "freed_bytes": out.get("freed_bytes"),
            }
    temp_removed = False
    if auto_tmp:
        shutil.rmtree(workdir, ignore_errors=True)
        temp_removed = not workdir.exists()
    doc["cleanup"] = {
        "staging_gc": gc_doc,
        "temp_removed": bool(temp_removed),
        "workdir": str(workdir),
        "workdir_kept": not auto_tmp,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="artifact_relay_demo.py",
        description="大文件中转端到端演练（合成数据 + fake OpenI，不需要真实凭据）")
    ap.add_argument("--tmp", default="",
                    help="工作目录（缺省自动新建临时目录并在结束时删除）")
    ap.add_argument("--size", type=float, default=DEFAULT_SIZE_MB,
                    help=f"合成文件大小 MiB（缺省 {DEFAULT_SIZE_MB}，上限 {MAX_SIZE_MB:g}）")
    ap.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK,
                    help=f"分片字节数（缺省 {DEFAULT_CHUNK}）")
    ap.add_argument("--json", action="store_true", help="输出完整结果 JSON")
    args = ap.parse_args(argv)
    try:
        doc = run_demo(args.tmp, args.size, args.chunk_size)
    except ValueError as exc:
        err_doc = {"schema": DEMO_SCHEMA, "ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err_doc, ensure_ascii=False, indent=2))
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 如实报失败
        err_doc = {"schema": DEMO_SCHEMA, "ok": False,
                   "error": f"{type(exc).__name__}: {exc}"}
        if args.json:
            print(json.dumps(err_doc, ensure_ascii=False, indent=2))
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        print(f"[hive.artifact.demo] ok={doc['ok']} 合成数据 "
              f"{doc['size_mb']:g} MiB ({doc['size_bytes']} 字节) "
              f"sha256={str(doc['sha256'])[:16]}…")
        for st in doc["steps"]:
            tag = "OK  " if st["ok"] else "FAIL"
            print(f"  [{tag}] {st['step']}: {st['detail']}")
        if doc.get("handoff"):
            print("handoff JSON（hive.artifact.handoff/v1）:")
            print(json.dumps(doc["handoff"], ensure_ascii=False, indent=2))
        if doc.get("cleanup"):
            c = doc["cleanup"]
            print(f"清理：staging_gc={c.get('staging_gc')} "
                  f"temp_removed={c.get('temp_removed')} "
                  f"（workdir={c.get('workdir')}）")
        if doc.get("error"):
            print(f"错误：{doc['error']}", file=sys.stderr)
    if doc.get("ok"):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""T-1646 验收：artifact_relay.py audit 指针审计（sha/过期/缺失/远端状态）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "artifact_relay.py"


def _env():
    env = {**os.environ}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.pop("HIVE_ARTIFACT_ROOT", None)
    return env


def _run(root: Path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_env(), timeout=60,
    )


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    (root / "tasks" / "T-1631.md").write_text(
        "---\nid: T-1631\ntitle: fake\n---\n", encoding="utf-8")
    (root / "artifacts").mkdir(exist_ok=True)
    return root


def _add(root: Path, tmp_path: Path, name: str, data: bytes, *extra):
    f = tmp_path / (name + ".bin")
    f.write_bytes(data)
    r = _run(root, "add", str(f), "--task", "T-1631", "--kind", "dataset",
             "--name", name, "--json", *extra)
    assert r.returncode == 0, r.stderr + r.stdout
    out = json.loads(r.stdout)
    return out["pointer"], f


def _pointer_path(root: Path, aid: str) -> Path:
    return root / "artifacts" / (aid + ".json")


def _edit_pointer(root: Path, aid: str, **updates):
    p = _pointer_path(root, aid)
    data = json.loads(p.read_text(encoding="utf-8"))
    data.update(updates)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")


def test_audit_normal_states_summary_and_readonly(tmp_path):
    root = _make_root(tmp_path)
    p_local, _ = _add(root, tmp_path, "local-ok", b"local-data")
    p_up, _ = _add(root, tmp_path, "uploaded-ok", b"uploaded-data")
    _edit_pointer(root, p_up["id"], state="uploaded",
                  remote_ref="openi:dataset/demo/uploaded-ok")
    p_exp, _ = _add(root, tmp_path, "expired-one", b"expired-data")
    _edit_pointer(root, p_exp["id"], state="expired",
                  expires_at="2020-01-01T00:00:00+00:00")
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
              for p in (root / "artifacts").iterdir()}

    r = _run(root, "audit", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["schema"] == "hive.artifact.audit/v1"
    assert res["ok"] is True and res["strict"] is False
    sm = res["summary"]
    assert sm["total"] == 3
    assert sm["by_state"] == {"local": 1, "uploaded": 1, "expired": 1}
    assert sm["expired"] == 1 and sm["expired_ids"] == [p_exp["id"]]
    assert sm["local_missing"] == 0 and sm["sha_mismatch"] == 0
    assert sm["missing_remote_ref"] == 0 and sm["invalid"] == 0
    assert sm["errors"] == 0 and sm["warnings"] == 1
    codes = {(i["artifact_id"], i["code"], i["severity"]) for i in res["issues"]}
    assert codes == {(p_exp["id"], "expired", "warn")}
    assert all(set(i) >= {"artifact_id", "code", "detail"} for i in res["issues"])

    # --strict 对 warn（过期）失败
    r_strict = _run(root, "audit", "--strict", "--json")
    assert r_strict.returncode == 1
    res2 = json.loads(r_strict.stdout)
    assert res2["ok"] is False and res2["strict"] is True

    # 只读：所有指针文件字节与 mtime 不变
    after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
             for p in (root / "artifacts").iterdir()}
    assert after == before


def test_audit_tampered_sha_size_missing_file_and_remote_ref(tmp_path):
    root = _make_root(tmp_path)
    p_sha, f_sha = _add(root, tmp_path, "sha-bad", b"original-content")
    f_sha.write_bytes(b"tampered-content")  # 同长度不同内容 → sha_mismatch
    p_size, f_size = _add(root, tmp_path, "size-bad", b"small")
    with open(f_size, "ab") as fh:
        fh.write(b"-appended")
    p_missing, f_missing = _add(root, tmp_path, "missing-local", b"gone")
    f_missing.unlink()
    p_remote, _ = _add(root, tmp_path, "uploaded-no-ref", b"uploaded")
    _edit_pointer(root, p_remote["id"], state="uploaded", remote_ref=None)

    r = _run(root, "audit", "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert res["ok"] is False
    sm = res["summary"]
    assert sm["total"] == 4
    assert sm["by_state"] == {"local": 3, "uploaded": 1, "expired": 0}
    assert sm["local_missing"] == 1
    assert sm["sha_mismatch"] >= 2
    assert sm["missing_remote_ref"] == 1
    by_code = {}
    for i in res["issues"]:
        by_code.setdefault(i["code"], set()).add(i["artifact_id"])
    assert p_sha["id"] in by_code["sha_mismatch"]
    assert p_size["id"] in by_code["size_mismatch"]
    assert p_missing["id"] in by_code["local_file_missing"]
    assert p_remote["id"] in by_code["missing_remote_ref"]
    assert all(i["severity"] == "error" for i in res["issues"]
               if i["code"] in ("sha_mismatch", "size_mismatch",
                                "local_file_missing", "missing_remote_ref"))


def test_audit_uploaded_missing_local_is_warn_strict_fails(tmp_path):
    root = _make_root(tmp_path)
    p_up, f_up = _add(root, tmp_path, "uploaded-cleaned", b"remote-only")
    _edit_pointer(root, p_up["id"], state="uploaded",
                  remote_ref="openi:dataset/demo/uploaded-cleaned")
    f_up.unlink()
    r = _run(root, "audit", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["summary"]["local_missing"] == 1
    issue = [i for i in res["issues"] if i["code"] == "local_file_missing"][0]
    assert issue["severity"] == "warn" and issue["artifact_id"] == p_up["id"]
    r2 = _run(root, "audit", "--strict", "--json")
    assert r2.returncode == 1
    assert json.loads(r2.stdout)["ok"] is False


def test_audit_bad_json_and_invalid_pointer(tmp_path):
    root = _make_root(tmp_path)
    (root / "artifacts" / "broken.json").write_text("{not-json", encoding="utf-8")
    (root / "artifacts" / "invalid.json").write_text(
        json.dumps({"schema": "wrong/v0", "id": "invalid"}, ensure_ascii=False),
        encoding="utf-8")
    r = _run(root, "audit", "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert res["ok"] is False
    sm = res["summary"]
    assert sm["total"] == 0 and sm["invalid"] == 2 and sm["errors"] == 2
    issues = {i["artifact_id"]: i for i in res["issues"]}
    assert issues["broken"]["code"] == "bad_json"
    assert issues["invalid"]["code"] == "invalid_pointer"
    assert all(i["severity"] == "error" for i in res["issues"])


def test_audit_empty_root_and_plain_output(tmp_path):
    root = _make_root(tmp_path)
    (root / "artifacts").rmdir()  # 没有 artifacts 目录也应正常
    r = _run(root, "audit", "--json")
    assert r.returncode == 0
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["summary"]["total"] == 0
    assert res["summary"]["by_state"] == {"local": 0, "uploaded": 0, "expired": 0}
    assert res["issues"] == []

    # 纯文本输出（有错误时 exit 1）
    root2 = _make_root(tmp_path)
    _add(root2, tmp_path, "ok-one", b"data")
    p_bad, f_bad = _add(root2, tmp_path, "plain-bad", b"data2")
    f_bad.write_bytes(b"DIFF")
    r2 = _run(root2, "audit")
    assert r2.returncode == 1
    assert "artifact 审计" in r2.stdout
    assert "sha_mismatch" in r2.stdout and p_bad["id"] in r2.stdout

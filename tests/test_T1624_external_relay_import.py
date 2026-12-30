# -*- coding: utf-8 -*-
"""T-1624 验收：hive external pull/list/show 导入外网提交（目录 + stub HTTP）。"""
from __future__ import annotations

import hashlib
import http.server
import io
import json
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import external_relay as relay  # noqa: E402


def _zip_bytes(tag: bytes = b"x") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("change.patch", b"diff --git a/x b/x\n" + tag)
    return buf.getvalue()


def _manifest(sid: str, data: bytes, **over):
    m = {
        "schema": "hiveteam.agent.submission/v1",
        "submission_id": sid,
        "card_id": "T-7101",
        "agent_id": "agent-a",
        "base": "main",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "message": "external patch",
        "bundle_type": "patch",
        "status": "pending_review",
        "created_at": "2026-12-30T10:00:00+00:00",
        "review_by": "",
        "review_at": "",
        "review_note": "",
    }
    m.update(over)
    return m


def _write_pair(src: Path, sid: str, data: bytes, manifest: dict = None):
    src.mkdir(parents=True, exist_ok=True)
    (src / (sid + ".zip")).write_bytes(data)
    (src / (sid + ".json")).write_text(
        json.dumps(manifest if manifest is not None else _manifest(sid, data)),
        encoding="utf-8")


SID = "sub_abcdef123456"


def test_pull_from_dir_import_idempotent_and_schema(tmp_path):
    hive_dir = tmp_path / "hive"
    src = tmp_path / "export"
    data = _zip_bytes(b"one")
    _write_pair(src, SID, data)
    results = relay.pull_from_dir(hive_dir, src)
    assert len(results) == 1 and results[0]["status"] == "imported"
    target = hive_dir / "inbox" / "external" / SID
    assert (target / "submission.zip").read_bytes() == data
    meta = json.loads((target / "metadata.json").read_text(encoding="utf-8"))
    assert meta["schema"] == relay.SCHEMA
    assert meta["submission_id"] == SID and meta["card_id"] == "T-7101"
    assert meta["agent_id"] == "agent-a" and meta["base"] == "main"
    assert meta["sha256"] == hashlib.sha256(data).hexdigest()
    assert meta["size"] == len(data) and meta["status"] == "pending_review"
    assert meta["source"].startswith("dir:") and meta["imported_at"]
    # 无临时目录残留
    assert not [p for p in (hive_dir / "inbox" / "external").iterdir()
                if p.name.startswith(".tmp-")]
    # 重复导入幂等（不重写）
    first_meta_text = (target / "metadata.json").read_text(encoding="utf-8")
    results2 = relay.pull_from_dir(hive_dir, src)
    assert results2[0]["status"] == "already"
    assert (target / "metadata.json").read_text(encoding="utf-8") == first_meta_text
    assert relay.list_imported(hive_dir)[0]["submission_id"] == SID
    assert relay.load_imported(hive_dir, SID)["submission_id"] == SID


def test_pull_from_dir_subdir_layout_and_submission_filter(tmp_path):
    hive_dir = tmp_path / "hive"
    src = tmp_path / "export"
    for i, tail in enumerate(("a", "b"), start=1):
        sid = f"sub_{'1'*8}{i:04d}"
        data = _zip_bytes(tail.encode())
        d = src / sid
        d.mkdir(parents=True)
        (d / "submission.zip").write_bytes(data)
        (d / "metadata.json").write_text(json.dumps(_manifest(sid, data)), encoding="utf-8")
    results = relay.pull_from_dir(hive_dir, src)
    assert {r["submission_id"] for r in results} == {"sub_111111110001", "sub_111111110002"}
    results2 = relay.pull_from_dir(hive_dir, src, submission_id="sub_111111110002")
    assert len(results2) == 1 and results2[0]["status"] == "already"
    with pytest.raises(relay.RelayError):
        relay.pull_from_dir(hive_dir, src, submission_id="sub_doesnotexist00")


def test_bad_sha_missing_field_and_partial_batch_no_write(tmp_path):
    hive_dir = tmp_path / "hive"
    # 坏 sha
    src1 = tmp_path / "badsha"
    data = _zip_bytes(b"bad")
    bad = _manifest(SID, data, sha256="0" * 64)
    _write_pair(src1, SID, data, bad)
    with pytest.raises(relay.RelayError) as e1:
        relay.pull_from_dir(hive_dir, src1)
    assert "sha256" in str(e1.value)
    assert not (hive_dir / "inbox" / "external" / SID).exists()
    # 缺字段
    src2 = tmp_path / "missing"
    m = _manifest(SID, data)
    m.pop("message")
    _write_pair(src2, SID, data, m)
    with pytest.raises(relay.RelayError) as e2:
        relay.pull_from_dir(hive_dir, src2)
    assert "缺字段" in str(e2.value) and "message" in str(e2.value)
    # 同批一好一坏：整批前置校验失败，不落任何提交
    src3 = tmp_path / "mixed"
    good_sid = "sub_222222220001"
    bad_sid = "sub_222222220002"
    d1 = _zip_bytes(b"good")
    d2 = _zip_bytes(b"bad2")
    _write_pair(src3, good_sid, d1)
    mb = _manifest(bad_sid, d2)
    mb.pop("card_id")
    _write_pair(src3, bad_sid, d2, mb)
    with pytest.raises(relay.RelayError):
        relay.pull_from_dir(hive_dir, src3)
    assert not (hive_dir / "inbox" / "external" / good_sid).exists()
    assert not (hive_dir / "inbox" / "external" / bad_sid).exists()


def test_duplicate_id_different_sha_rejected_and_bad_zip(tmp_path):
    hive_dir = tmp_path / "hive"
    src = tmp_path / "export"
    data1 = _zip_bytes(b"one")
    _write_pair(src, SID, data1)
    relay.pull_from_dir(hive_dir, src)
    # 同 id 不同内容/不同 sha → 拒绝覆盖
    data2 = _zip_bytes(b"two")
    _write_pair(src, SID, data2)
    with pytest.raises(relay.RelayError) as e:
        relay.pull_from_dir(hive_dir, src)
    assert "sha256 不同" in str(e.value)
    target = hive_dir / "inbox" / "external" / SID
    assert (target / "submission.zip").read_bytes() == data1
    # 路径穿越 zip 拒绝
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.py", b"x")
    trav = buf.getvalue()
    src2 = tmp_path / "traversal"
    sid2 = "sub_333333330001"
    _write_pair(src2, sid2, trav, _manifest(sid2, trav))
    with pytest.raises(relay.RelayError):
        relay.pull_from_dir(hive_dir, src2)
    assert not (hive_dir / "inbox" / "external" / sid2).exists()


def test_cli_external_pull_list_show_with_dir(tmp_path):
    hive_dir = tmp_path / "hive"
    src = tmp_path / "export"
    data = _zip_bytes(b"cli")
    _write_pair(src, SID, data)

    def run(*args):
        return subprocess.run(
            [sys.executable, str(ROOT / "hive.py"), "--dir", str(hive_dir),
             "external"] + list(args),
            capture_output=True, text=True, cwd=str(ROOT), timeout=30)

    r = run("pull", "--from-dir", str(src), "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True and out["count"] == 1
    assert out["results"][0]["status"] == "imported"
    r2 = run("pull", "--from-dir", str(src))
    assert r2.returncode == 0 and "already:" in r2.stdout
    r3 = run("list", "--json")
    assert r3.returncode == 0
    listed = json.loads(r3.stdout)
    assert listed["count"] == 1 and listed["submissions"][0]["submission_id"] == SID
    r4 = run("show", SID, "--json")
    assert r4.returncode == 0
    assert json.loads(r4.stdout)["schema"] == relay.SCHEMA
    r5 = run("show", "sub_doesnotexist00")
    assert r5.returncode == 1
    r6 = run("pull", "--from-dir", str(src), "--url", "http://127.0.0.1:1")
    assert r6.returncode == 2


def test_url_pull_with_stub_http_and_no_token_leak(tmp_path):
    secret = "admin-super-secret-token-1624"
    sid = "sub_444444440001"
    data = _zip_bytes(b"http")
    meta = _manifest(sid, data)
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            auth = self.headers.get("Authorization")
            seen.append((self.path, auth))
            if auth != "Bearer " + secret:
                body = json.dumps({"error": "unauthorized", "code": 401}).encode()
                self.send_response(401)
            elif self.path.startswith("/api/agent/admin/submissions?"):
                body = json.dumps({"schema": "hiveteam.agent.submissions/v1",
                                   "count": 1, "submissions": [meta]}).encode()
                self.send_response(200)
            elif self.path == f"/api/agent/admin/submissions/{sid}/download":
                body = data
                self.send_response(200)
            else:
                body = json.dumps({"error": "not_found"}).encode()
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                          daemon=True)
    th.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        tf = tmp_path / "admin.token"
        tf.write_text(secret + "\n", encoding="utf-8")
        hive_dir = tmp_path / "hive"
        results = relay.pull_from_url(hive_dir, url, str(tf))
        assert len(results) == 1 and results[0]["status"] == "imported"
        target = hive_dir / "inbox" / "external" / sid
        assert (target / "submission.zip").read_bytes() == data
        saved = json.loads((target / "metadata.json").read_text(encoding="utf-8"))
        assert saved["source"] == "url:" + url
        assert any(p.startswith("/api/agent/admin/submissions?status=pending_review")
                   for p, _ in seen)
        assert any(p == f"/api/agent/admin/submissions/{sid}/download" for p, _ in seen)
        # CLI URL 模式 + token 不打印
        hive_dir2 = tmp_path / "hive2"
        r = subprocess.run(
            [sys.executable, str(ROOT / "hive.py"), "--dir", str(hive_dir2),
             "external", "pull", "--url", url, "--token-file", str(tf), "--json"],
            capture_output=True, text=True, cwd=str(ROOT), timeout=30)
        assert r.returncode == 0, r.stderr
        assert secret not in r.stdout and secret not in r.stderr
        assert json.loads(r.stdout)["results"][0]["status"] == "imported"
        # 坏 token → 401 且不回显 token
        tf_bad = tmp_path / "bad.token"
        tf_bad.write_text("wrong-secret-token-xyz\n", encoding="utf-8")
        r2 = subprocess.run(
            [sys.executable, str(ROOT / "hive.py"), "--dir", str(tmp_path / "hive3"),
             "external", "pull", "--url", url, "--token-file", str(tf_bad)],
            capture_output=True, text=True, cwd=str(ROOT), timeout=30)
        assert r2.returncode == 1 and "401" in r2.stderr
        assert "wrong-secret-token-xyz" not in r2.stdout
        assert "wrong-secret-token-xyz" not in r2.stderr
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)

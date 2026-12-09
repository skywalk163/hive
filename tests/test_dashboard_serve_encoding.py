"""看板状态通道的编码回归：cp936 与 UTF-8 BOM 曾在 Windows 上让看板永不刷新。

两条真实故障（2026-10-28 实测）：

1. `refresh_loop` 用 `subprocess.run(["python3", ...])` 且不指定编码，子进程 stdout
   走 Windows 默认 cp936，`hive status --json` 碰到 `✓` 直接 UnicodeEncodeError 退出
   （rc=1、stdout 空）→ 状态文件永远写不出来 → `/api/status` 一直 503，看板停在旧快照；
2. 状态文件被 PowerShell 重定向写过一次，带 UTF-8 BOM，`json.loads` 抛
   "Unexpected UTF-8 BOM" → `/api/status` 500。
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

DASH = Path(__file__).resolve().parents[1] / "dashboard"
sys.path.insert(0, str(DASH))

import serve  # noqa: E402


def _serve_once(status_path):
    """在随机端口起一个真实看板服务，返回 (base_url, shutdown)。"""
    srv = serve.ThreadingHTTPServer(("127.0.0.1", 0), serve.build_handler(str(status_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d" % srv.server_address[1], srv.shutdown


def test_api_status_accepts_utf8_bom(tmp_path):
    """带 BOM 的状态文件也必须能读（PowerShell 重定向的历史产物）。"""
    status = tmp_path / "status.json"
    rows = [{"id": "T-0001", "title": "示例", "state": "ready"}]
    status.write_text("\ufeff" + json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    base, shutdown = _serve_once(status)
    try:
        with urllib.request.urlopen(base + "/api/status", timeout=10) as r:
            assert r.status == 200
            data = json.loads(r.read().decode("utf-8"))
    finally:
        shutdown()
    assert data[0]["id"] == "T-0001"


def test_api_status_missing_file_is_503(tmp_path):
    base, shutdown = _serve_once(tmp_path / "nope.json")
    try:
        with urllib.request.urlopen(base + "/api/status", timeout=10) as r:
            raise AssertionError("缺状态文件应当 503，实际 %s" % r.status)
    except urllib.error.HTTPError as exc:
        assert exc.code == 503
    finally:
        shutdown()


def test_refresh_uses_utf8_and_current_interpreter():
    """子进程必须带 UTF-8 环境与当前解释器，不许硬编码 python3。"""
    src = (DASH / "serve.py").read_text(encoding="utf-8")
    # 允许 `sys.executable or "python3"` 这种兜底，但不许把 python3 直接当 argv 首元素
    assert '["python3"' not in src, "不得硬编码 python3 作为子进程解释器"
    assert "sys.executable" in src
    assert "PYTHONIOENCODING" in src and "PYTHONUTF8" in src
    assert 'encoding="utf-8-sig"' in src, "状态文件读取要兼容 BOM"
    # refresh_loop 的两个 subprocess.run 都要带 env + encoding。
    # T-0538 之后两处都用 DETACHED_PYTHON_ENV（= PYTHON_ENV + DETACHED_ENV），
    # 不能只数 PYTHON_ENV 字面量，否则会把已经修好的代码判红。
    assert (src.count("env=PYTHON_ENV")
            + src.count("env=DETACHED_PYTHON_ENV")) >= 2
    assert src.count('encoding="utf-8"') >= 2


# ---- 传输层：gzip + ETag/304（T-0736）--------------------------------- #

def _big_status(tmp_path, rows=60):
    """造一份 > GZIP_MIN_BYTES 的状态文件（586 卡时是 3MB 量级）。"""
    status = tmp_path / "status.json"
    data = [{"id": "T-%04d" % i, "title": "任务 %d" % i, "state": "ready",
             "result_summary": "占位文本 " * 8} for i in range(rows)]
    status.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return status


def _request(base, path, headers=None):
    """裸 HTTP 请求（urllib 会自己改 Accept-Encoding，这里要精确控制）。"""
    import http.client
    host, _, port = base.split("//", 1)[1].partition(":")
    if "/" in port:
        port = port.split("/", 1)[0]
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_api_status_gzip_roundtrip(tmp_path):
    """Accept-Encoding: gzip → Content-Encoding: gzip，解压后与原文一致。"""
    import gzip
    base, shutdown = _serve_once(_big_status(tmp_path))
    try:
        plain_status, plain_headers, plain = _request(base, "/api/status")
        assert plain_status == 200
        assert "Content-Encoding" not in plain_headers
        assert len(plain) >= serve.GZIP_MIN_BYTES

        gz_status, gz_headers, gz = _request(
            base, "/api/status", {"Accept-Encoding": "gzip"})
        assert gz_status == 200
        assert gz_headers.get("Content-Encoding") == "gzip"
        assert gz_headers.get("Vary") == "Accept-Encoding"
        assert len(gz) < len(plain), "3MB → 几百 KB 才有意义"
        assert gzip.decompress(gz) == plain
    finally:
        shutdown()


def test_api_status_etag_then_304(tmp_path):
    """同一份快照：第二次带 If-None-Match 回 304 且无体。"""
    base, shutdown = _serve_once(_big_status(tmp_path))
    try:
        status, headers, body = _request(base, "/api/status")
        assert status == 200
        etag = headers.get("ETag")
        assert etag and etag.startswith('"')
        assert body

        status2, headers2, body2 = _request(
            base, "/api/status", {"If-None-Match": etag})
        assert status2 == 304
        assert body2 == b""
        assert headers2.get("ETag") == etag

        # 不匹配的 ETag 照旧 200 全量，不能被 304 吞掉
        status3, _h3, body3 = _request(
            base, "/api/status", {"If-None-Match": '"nope"'})
        assert status3 == 200 and body3 == body
    finally:
        shutdown()


def test_api_status_reports_refresh_meta(tmp_path):
    """节拍元信息：响应头 + dict 形态的 refresh 字段（旧客户端忽略即可）。"""
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"tasks": [{"id": "T-0001", "state": "ready"}],
                                  "sync_health": {}}), encoding="utf-8")
    serve.touch_refresh_stamp(status, duration_s=138.4, busy=False)
    base, shutdown = _serve_once(status)
    try:
        code, headers, body = _request(base, "/api/status")
        assert code == 200
        assert headers.get("X-Hive-Refresh-Busy") == "0"
        assert float(headers["X-Hive-Snapshot-Age-S"]) >= 0
        assert headers.get("X-Hive-Refresh-Duration-S") == "138.400"
        payload = json.loads(body.decode("utf-8"))
        assert payload["refresh"]["last_duration_s"] == 138.4
        assert payload["refresh"]["busy"] is False
    finally:
        shutdown()
# -*- coding: utf-8 -*-
"""T-1644 验收：scripts/secret_scan.py 工作区密钥扫描（脱敏/排除演示 key）。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "secret_scan.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60,
    )


def test_clean_workspace_passes_and_demo_key_skipped(tmp_path):
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    (ws / "proofs").mkdir()
    (ws / "README.md").write_text("# clean workspace\n", encoding="utf-8")
    (ws / "docs" / "guide.md").write_text("use $OPENI_TOKEN env\n", encoding="utf-8")
    (ws / "proofs" / "pilot-demo.key").write_text(
        "DEMO ONLY - NON-SENSITIVE\n" + "-----BEGIN " + "PRIVATE KEY-----\nnot-real\n",
        encoding="utf-8")
    r = _run("--path", str(ws), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["schema"] == "hive.secret.scan/v1"
    assert res["ok"] is True and res["errors"] == 0 and res["warnings"] == 0
    assert res["checked"] >= 2
    assert res["issues"] == []
    assert res["skipped_demo_key"] == ["proofs/pilot-demo.key"]
    r2 = _run("--path", str(ws), "--strict", "--json")
    assert r2.returncode == 0
    assert json.loads(r2.stdout)["ok"] is True


def test_hard_tokens_hit_redacted_and_exit1(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ghp = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    sk = "sk-" + "B2c3D4e5F6g7H8i9J0k1L2m3N4o5"
    pat = "github_pat_" + "C3d4E5f6G7h8I9j0K1l2M3n4"
    pem = "-----BEGIN RSA " + "PRIVATE KEY-----"
    openi_val = "D4e5F6g7H8i9J0k1L2m3"
    (ws / "notes.txt").write_text(
        "github: " + ghp + "\n"
        "openai: " + sk + "\n"
        "pat: " + pat + "\n"
        "openi_token = " + openi_val + "\n"
        + pem + "\nMIIEowIBAAKCAQEA\n",
        encoding="utf-8")
    r = _run("--path", str(ws), "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert res["ok"] is False and res["errors"] >= 5
    codes = {i["code"] for i in res["issues"]}
    assert {"github_token", "github_pat", "openai_sk", "openi_token",
            "private_key_block"} <= codes
    # 不回显明文（stdout / stderr / JSON 均不得出现）
    blob = r.stdout + r.stderr + json.dumps(res, ensure_ascii=False)
    for raw in (ghp, sk, pat, openi_val, "MIIEowIBAAKCAQEA"):
        assert raw not in blob
    # 脱敏格式：前 4 后 4，或 sha256 短哈希
    by_code = {}
    for i in res["issues"]:
        by_code.setdefault(i["code"], []).append(i)
    assert by_code["github_token"][0]["preview"] == ghp[:4] + "…" + ghp[-4:]
    assert by_code["private_key_block"][0]["preview"].startswith("sha256:")
    assert by_code["openai_sk"][0]["preview"] == sk[:4] + "…" + sk[-4:]
    # 纯文本模式也不泄露明文
    r_txt = _run("--path", str(ws))
    assert r_txt.returncode == 1
    assert ghp not in r_txt.stdout + r_txt.stderr
    assert "secret_scan: scanned=" in r_txt.stdout


def test_password_assignment_warning_strict_fails(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "deploy.py").write_text(
        "DB_PASSWORD = \"hunter2hunter2\"\n"
        "password = \"changeme\"\n"
        "api_key = \"${API_KEY}\"\n"
        "secret = getenv('X')\n"
        "token = os.environ[\"TOKEN\"]\n",
        encoding="utf-8")
    r = _run("--path", str(ws), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["errors"] == 0
    assert res["warnings"] == 1
    issue = [i for i in res["issues"] if i["code"] == "password_assignment"][0]
    assert issue["severity"] == "warning"
    assert "hunter2hunter2" not in r.stdout + r.stderr
    assert issue["preview"] == "hunt…ter2"
    # --strict 对 warning 也失败
    r2 = _run("--path", str(ws), "--strict", "--json")
    assert r2.returncode == 1
    res2 = json.loads(r2.stdout)
    assert res2["ok"] is False and res2["strict"] is True
    # 纯文本同样不打印明文
    r3 = _run("--path", str(ws), "--strict")
    assert r3.returncode == 1
    assert "hunter2hunter2" not in r3.stdout + r3.stderr


def test_secret_filenames_and_demo_key_exclusion(tmp_path):
    ws = tmp_path / "ws"
    (ws / "proofs").mkdir(parents=True)
    (ws / ".env").write_text("FOO=bar\n", encoding="utf-8")
    (ws / "deploy.key").write_text("not-a-real-key\n", encoding="utf-8")
    (ws / "proofs" / "pilot-demo.key").write_text(
        "DEMO ONLY - NON-SENSITIVE LOCAL HMAC KEY - NOT A SECRET\n",
        encoding="utf-8")
    r = _run("--path", str(ws), "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    paths = {i["path"] for i in res["issues"] if i["code"] == "secret_file"}
    assert {".env", "deploy.key"} <= paths
    assert "proofs/pilot-demo.key" not in {i["path"] for i in res["issues"]}
    assert res["skipped_demo_key"] == ["proofs/pilot-demo.key"]


def test_single_file_binary_and_large_file_skipped(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    token = "ghp_" + "E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    one = ws / "one.txt"
    one.write_text("token=" + token + "\n", encoding="utf-8")
    r = _run("--path", str(one), "--json")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert res["checked"] == 1 and res["errors"] == 1
    assert res["path"] == str(one)

    # 二进制（含 NUL）与超过 1MB 的大文件跳过
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    (ws2 / "blob.bin").write_bytes(b"\x00" + token.encode() + b"\x00")
    (ws2 / "huge.txt").write_text("x" * (1024 * 1024 + 10) + token + "\n",
                                  encoding="utf-8")
    (ws2 / "img.png").write_text(token, encoding="utf-8")
    r2 = _run("--path", str(ws2), "--json")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    res2 = json.loads(r2.stdout)
    assert res2["ok"] is True and res2["issues"] == []


def test_bad_path_exit2_json_and_plain(tmp_path):
    missing = tmp_path / "no-such-dir"
    r = _run("--path", str(missing), "--json")
    assert r.returncode == 2
    res = json.loads(r.stdout)
    assert res["schema"] == "hive.secret.scan/v1"
    assert res["ok"] is False and "error" in res
    assert res["issues"] == []
    r2 = _run("--path", str(missing))
    assert r2.returncode == 2
    assert "错误" in r2.stderr and r2.stdout.strip() == ""

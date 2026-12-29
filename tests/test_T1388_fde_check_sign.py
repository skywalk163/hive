"""T-1388 签字记录校验接入 fde_check 判据（临时协调仓）。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_check.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

PLAN_OK = """# 轻量计划：g1

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版 | 启动 | 基线 |
"""


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    # LF 行尾写盘（T-1423）：doc_sha256 按字节计算，Windows 默认 newline 写 CRLF 会假失败。
    p.write_bytes(text.encode("utf-8"))
    return p


def _doc(status="已签字", series="g1") -> str:
    return ("# Discovery：g1\n\n"
            f"> 当前状态：{status}\n"
            f"> 关联任务组：{series}\n"
            "> 业务负责人签字：张三（负责人）\n")


def _card(tid="T-2001", ref="discovery/g1.md", status="signed",
          outcome="每周少做 3 次手工核对", series="g1") -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive", "state: ready"]
    if ref is not None:
        lines.append(f"discovery_ref: {ref}")
    if status is not None:
        lines.append(f"discovery_status: {status}")
    if outcome is not None:
        lines.append(f"business_outcome: {outcome}")
    if series is not None:
        lines.append(f"series: {series}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _event(action="sign", doc_text="", prev_hash="", seq=1):
    ev = {
        "seq": seq, "action": action, "signer": "张三", "role": "负责人",
        "at": "2026-12-29T09:00:00+08:00", "note": "",
        "doc_sha256": hashlib.sha256(doc_text.encode("utf-8")).hexdigest(),
        "prev_hash": prev_hash,
    }
    ev["hash"] = hive_fde.sign_event_hash(ev)
    return ev


def _sign_record(group: str, events: list) -> str:
    return json.dumps({
        "schema": "fde.sign/v1", "series": group,
        "doc": f"discovery/{group}.md", "events": events,
    }, ensure_ascii=False, indent=2)


def _green(root: Path, *, with_sign=True):
    doc_text = _doc()
    _write(root, "discovery/g1.md", doc_text)
    if with_sign:
        _write(root, "discovery/g1.sign.json",
               _sign_record("g1", [_event("sign", doc_text)]))
    _write(root, "plans/g1-plan.md", PLAN_OK)
    _write(root, "tasks/T-2001.md", _card())
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


def _codes(data):
    return {i["code"] for i in data["issues"]}


def test_green_with_valid_sign_record(tmp_path):
    p, data = _json(_green(tmp_path))
    assert p.returncode == 0, p.stdout
    assert data["ok"] is True and data["errors"] == 0 and data["issues"] == []


def test_signed_card_missing_sign_record(tmp_path):
    root = _green(tmp_path, with_sign=False)
    p, data = _json(root)
    assert p.returncode == 1
    assert "missing_sign_record" in _codes(data)
    assert any("g1" in i["message"] for i in data["issues"])


def test_tampered_doc_after_sign(tmp_path):
    root = _green(tmp_path)
    doc = root / "discovery" / "g1.md"
    doc.write_bytes((doc.read_text(encoding="utf-8") + "\n偷偷加一句\n")
                    .encode("utf-8"))
    p, data = _json(root)
    assert p.returncode == 1
    assert "signed_doc_tampered" in _codes(data)


def test_broken_hash_and_prev_hash(tmp_path):
    root = _green(tmp_path)
    sp = root / "discovery" / "g1.sign.json"
    rec = json.loads(sp.read_text(encoding="utf-8"))
    rec["events"][0]["hash"] = "0" * 64
    sp.write_bytes(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
    p, data = _json(root)
    assert p.returncode == 1
    assert "sign_chain_broken" in _codes(data)

    # 两条事件，第二条 prev_hash 断裂
    root2 = tmp_path / "case2"
    doc_text = _doc()
    _write(root2, "discovery/g1.md", doc_text)
    e1 = _event("sign", doc_text, "", 1)
    e2 = _event("expire", doc_text, "badprev", 2)
    _write(root2, "discovery/g1.sign.json", _sign_record("g1", [e1, e2]))
    _write(root2, "plans/g1-plan.md", PLAN_OK)
    _write(root2, "tasks/T-2001.md", _card(status="expired"))
    p2, data2 = _json(root2)
    assert p2.returncode == 1
    assert "sign_chain_broken" in _codes(data2)


def test_expire_event_but_doc_still_signed(tmp_path):
    root = _green(tmp_path)
    doc_text = _doc()
    e1 = _event("sign", doc_text, "", 1)
    # expire 事件针对同一文档字节，链合法；但文档没改成已过期
    e2 = _event("expire", doc_text, e1["hash"], 2)
    _write(root, "discovery/g1.sign.json", _sign_record("g1", [e1, e2]))
    p, data = _json(root)
    assert p.returncode == 1
    codes = _codes(data)
    assert "status_mismatch" in codes
    assert "sign_not_active" in codes


def test_expired_doc_and_card_consistent_no_error(tmp_path):
    root = _green(tmp_path)
    doc_text = _doc(status="已过期")
    e1 = _event("sign", _doc(), "", 1)
    e2 = _event("expire", doc_text, e1["hash"], 2)
    _write(root, "discovery/g1.md", doc_text)
    _write(root, "discovery/g1.sign.json", _sign_record("g1", [e1, e2]))
    _write(root, "tasks/T-2001.md", _card(status="expired"))
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["errors"] == 0


def test_non_signed_card_does_not_require_sign_record(tmp_path):
    root = _green(tmp_path, with_sign=False)
    _write(root, "tasks/T-2001.md", _card(status="pending"))
    _write(root, "discovery/g1.md", _doc(status="待访谈"))
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["errors"] == 0


def test_real_hive_dir_passes():
    p = _run(ROOT)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "0 error" in p.stdout
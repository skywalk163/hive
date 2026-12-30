"""T-1631：artifact 指针登记 scripts/artifact_relay.py add/list/show/verify。

钉住的口径：
1. add 计算 sha256/size/mtime 写 artifacts/<id>.json（schema hive.artifact/v1，
   字段 id,task,kind,name,sha256,size,backend,local_path,remote_ref,state,
   created_at,expires_at,note）；id 稳定可读、不含空格/路径分隔符；
2. 不复制二进制：artifacts/ 下只有 JSON 指针，源文件内容不进指针；
3. list/show/verify：verify 校验 schema、本地文件存在时 sha/size 一致、
   过期标记；坏 sha / 被篡改指针 verify 失败 exit 1；
4. 重复 add（同内容）幂等；同名不同内容拒绝（exit 1），--force 才覆盖；
5. 拒绝密钥文件 / 目录 / 不存在文件 / 任务不存在（exit 2，不落指针）。
"""
from __future__ import annotations

import hashlib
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
        env=_env(),
    )


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "T-1631.md").write_text(
        "---\nid: T-1631\ntitle: fake\n---\n", encoding="utf-8")
    (root / "artifacts").mkdir()
    return root


def _make_file(tmp_path: Path, name="mnist train.bin", data=b"hello-artifact") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _add(root: Path, f: Path, *extra):
    return _run(root, "add", str(f), "--task", "T-1631", "--kind", "dataset",
                "--name", "MNIST Train", "--json", *extra)


def test_add_writes_pointer_schema_and_does_not_copy_binary(tmp_path):
    root = _make_root(tmp_path)
    payload = b"x" * (300 * 1024)
    f = _make_file(tmp_path, "数据集 v1.bin", payload)
    r = _add(root, f, "--note", "first", "--expire-days", "7")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True and out["existed"] is False
    ptr = out["pointer"]
    assert ptr["schema"] == "hive.artifact/v1"
    assert ptr["task"] == "T-1631" and ptr["kind"] == "dataset"
    assert ptr["name"] == "MNIST Train"
    assert ptr["sha256"] == hashlib.sha256(payload).hexdigest()
    assert ptr["size"] == len(payload)
    assert ptr["backend"] == "local" and ptr["state"] == "local"
    assert ptr["remote_ref"] is None
    assert ptr["note"] == "first"
    assert ptr["expires_at"] and ptr["created_at"]
    assert ptr["mtime"]
    # id 稳定可读、不含空格/路径分隔符
    aid = ptr["id"]
    assert aid == "t-1631-dataset-mnist-train"
    assert " " not in aid and "/" not in aid and "\\" not in aid
    # 指针落在 artifacts/<id>.json，且 artifacts/ 下只有 JSON（不复制二进制）
    files = sorted((root / "artifacts").iterdir())
    assert [p.name for p in files] == [f"{aid}.json"]
    on_disk = json.loads(files[0].read_text(encoding="utf-8"))
    assert on_disk == ptr
    assert files[0].stat().st_size < 4096
    assert "x" * 100 not in files[0].read_text(encoding="utf-8")


def test_non_ascii_name_gets_stable_valid_id(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "data.bin", b"abc")
    r1 = _run(root, "add", str(f), "--task", "T-1631", "--kind", "model",
              "--name", "光明模型", "--json")
    assert r1.returncode == 0, r1.stderr
    ptr = json.loads(r1.stdout)["pointer"]
    assert ptr["id"].startswith("t-1631-model-art-")
    assert " " not in ptr["id"]
    # 同参数重跑仍是同一个 id（幂等）
    r2 = _run(root, "add", str(f), "--task", "T-1631", "--kind", "model",
              "--name", "光明模型", "--json")
    assert r2.returncode == 0
    assert json.loads(r2.stdout)["existed"] is True
    assert json.loads(r2.stdout)["pointer"]["id"] == ptr["id"]


def test_list_show_and_verify_ok(tmp_path):
    root = _make_root(tmp_path)
    f1 = _make_file(tmp_path, "a.bin", b"aaa")
    f2 = _make_file(tmp_path, "b.bin", b"bbb")
    assert _add(root, f1).returncode == 0
    r2 = _run(root, "add", str(f2), "--task", "T-1631", "--kind", "model",
              "--name", "llm", "--json")
    assert r2.returncode == 0
    lst = _run(root, "list", "--json")
    assert lst.returncode == 0
    data = json.loads(lst.stdout)
    assert data["schema"] == "hive.artifact.list/v1"
    assert data["count"] == 2
    assert [a["name"] for a in data["artifacts"]] == ["MNIST Train", "llm"]
    # 过滤
    only_model = json.loads(_run(root, "list", "--kind", "model", "--json").stdout)
    assert only_model["count"] == 1 and only_model["artifacts"][0]["name"] == "llm"
    # show
    show = _run(root, "show", "t-1631-dataset-mnist-train", "--json")
    assert show.returncode == 0
    assert json.loads(show.stdout)["sha256"] == hashlib.sha256(b"aaa").hexdigest()
    assert _run(root, "show", "no-such-id").returncode == 1
    # verify 全部通过
    ver = _run(root, "verify", "--json")
    assert ver.returncode == 0, ver.stdout
    vd = json.loads(ver.stdout)
    assert vd["schema"] == "hive.artifact.verify/v1"
    assert vd["ok"] is True and vd["checked"] == 2 and vd["failed"] == 0
    assert vd["expired"] == []


def test_duplicate_add_idempotent_and_conflict(tmp_path):
    root = _make_root(tmp_path)
    f = tmp_path / "d.bin"
    f.write_bytes(b"v1")
    r1 = _add(root, f)
    assert r1.returncode == 0
    p1 = json.loads(r1.stdout)["pointer"]
    r2 = _add(root, f)
    assert r2.returncode == 0
    out2 = json.loads(r2.stdout)
    assert out2["existed"] is True and out2["updated"] is False
    assert out2["pointer"]["created_at"] == p1["created_at"]
    # 同 id 内容变了 → 默认拒绝 exit 1，指针不变
    f.write_bytes(b"v2-different")
    r3 = _add(root, f)
    assert r3.returncode == 1
    assert "同名" in r3.stderr or "内容不同" in r3.stderr
    still = json.loads(_run(root, "show", p1["id"], "--json").stdout)
    assert still["sha256"] == p1["sha256"]
    # --force 才覆盖重写
    r4 = _add(root, f, "--force")
    assert r4.returncode == 0
    out4 = json.loads(r4.stdout)
    assert out4["updated"] is True
    assert out4["pointer"]["sha256"] == hashlib.sha256(b"v2-different").hexdigest()
    assert out4["pointer"]["created_at"] == p1["created_at"]
    assert out4["pointer"]["state"] == "local"


def test_verify_detects_bad_sha_and_tampered_file(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "d.bin", b"good")
    ptr = json.loads(_add(root, f).stdout)["pointer"]
    pfile = root / "artifacts" / f"{ptr['id']}.json"
    # 1) 本地文件被篡改：sha 不一致 → verify 失败 exit 1
    f.write_bytes(b"tampered")
    r = _run(root, "verify", ptr["id"], "--json")
    assert r.returncode == 1
    vd = json.loads(r.stdout)
    assert vd["ok"] is False and vd["failed"] == 1
    assert any("sha256 不一致" in x for x in vd["items"][0]["problems"])
    # 2) 指针里 sha 形状不对（坏 sha）→ verify 失败 exit 1
    bad = json.loads(pfile.read_text(encoding="utf-8"))
    bad["sha256"] = "not-a-sha"
    pfile.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    r2 = _run(root, "verify", "--json")
    assert r2.returncode == 1
    vd2 = json.loads(r2.stdout)
    assert vd2["ok"] is False
    assert any("sha256" in x for x in vd2["items"][0]["problems"])
    # list 能如实展示坏指针
    lst = json.loads(_run(root, "list", "--json").stdout)
    assert lst["artifacts"][0]["state"] == "invalid"


def test_verify_expired_marker_and_missing_local_file(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "d.bin", b"exp")
    ptr = json.loads(_add(root, f, "--expire-days", "2").stdout)["pointer"]
    pfile = root / "artifacts" / f"{ptr['id']}.json"
    data = json.loads(pfile.read_text(encoding="utf-8"))
    data["expires_at"] = "2020-01-01T00:00:00+08:00"
    pfile.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    vd = json.loads(_run(root, "verify", "--json").stdout)
    assert vd["ok"] is True  # 过期只是标记，不改变文件完整性
    assert vd["expired"] == [ptr["id"]]
    assert vd["items"][0]["expired"] is True
    txt = _run(root, "verify").stdout
    assert "过期" in txt
    # 本地文件没了且 state=local → 校验失败
    f.unlink()
    r = _run(root, "verify", ptr["id"], "--json")
    assert r.returncode == 1
    assert "本地文件不存在" in json.loads(r.stdout)["items"][0]["problems"][0]


def test_add_rejects_secret_dir_missing_and_unknown_task(tmp_path):
    root = _make_root(tmp_path)
    okf = _make_file(tmp_path, "ok.bin", b"ok")
    # 目录
    d = tmp_path / "somedir"
    d.mkdir()
    assert _add(root, d).returncode == 2
    # 不存在
    assert _add(root, tmp_path / "nope.bin").returncode == 2
    # 密钥后缀 / .env / 私钥内容
    key = _make_file(tmp_path, "leak.key", b"secret")
    assert _add(root, key).returncode == 2
    envf = _make_file(tmp_path, ".env", b"A=1")
    assert _add(root, envf).returncode == 2
    priv = _make_file(tmp_path, "id_rsa",
                      b"-----BEGIN OPENSSH " + b"PRIVATE KEY-----\nabc")
    assert _add(root, priv).returncode == 2
    disguised = _make_file(tmp_path, "notes.txt",
                           b"-----BEGIN RSA " + b"PRIVATE KEY-----\nMIIE")
    assert _add(root, disguised).returncode == 2
    # 任务不存在
    r = _run(root, "add", str(okf), "--task", "T-9999", "--kind", "dataset",
             "--name", "x", "--json")
    assert r.returncode == 2
    assert "任务不存在" in r.stderr
    # 以上都不应落指针
    assert list((root / "artifacts").iterdir()) == []


def test_kind_backend_and_expire_validation(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "ok.bin", b"ok")
    assert _run(root, "add", str(f), "--task", "T-1631", "--kind", "other",
                "--name", "x").returncode == 2
    assert _add(root, f, "--backend", "s3").returncode == 2
    assert _add(root, f, "--expire-days", "0").returncode == 2
    r = _add(root, f, "--backend", "openi")
    assert r.returncode == 0
    assert json.loads(r.stdout)["pointer"]["backend"] == "openi"

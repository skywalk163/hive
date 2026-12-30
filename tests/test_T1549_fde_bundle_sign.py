"""T-1549 判据：交付包签名 hive fde bundle sign <zip> --key-file + bundle verify --key-file。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

DOC_TMPL = """# Discovery：{group}

> 当前状态：待访谈
> 关联任务组：{group}
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周手工拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏看板演示 | 1 周 |
| 成功标准 | 每周少做 3 次手工核对 | 可感知 |
| 业务负责人签字 | （待签） | 与机读行一致 |
| 当前状态 | 待访谈 | 与机读行一致 |
| 关联任务组 | {group} | 与卡面一致 |
"""

KEY_REL = "proofs/test.key"
KEY_BYTES = b"bundle-hmac-key-not-secret\n"


def _write(path: Path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _setup(world, group: str, key_bytes: bytes = KEY_BYTES):
    _write(world.hive1 / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(world.hive1 / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n"
           "|---|---|---|---|\n| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    _write(world.hive1 / KEY_REL, key_bytes)


def _make_bundle(world, group: str, name: str = "pkg.zip") -> Path:
    zp = world.root / "dist" / name
    p = world.hive("fde", "bundle", group, "--out", str(zp), check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert zp.is_file()
    return zp


def _sign(world, zp: Path, key_rel: str = KEY_REL):
    return world.hive("fde", "bundle", "sign", str(zp), "--key-file", key_rel,
                      "--json", check=False)


def test_bundle_sign_writes_sidecar_and_verify_ok(world):
    _setup(world, "g-s")
    zp = _make_bundle(world, "g-s")

    p = _sign(world, zp)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.bundle.sig/v1"
    assert d["ok"] is True and d["algorithm"] == "HMAC-SHA256"
    assert d["zip_sha256"] == hashlib.sha256(zp.read_bytes()).hexdigest()
    assert d["at"] and len(d["mac"]) == 64

    sig_path = Path(str(zp) + ".sig.json")
    assert sig_path.is_file()
    sig = json.loads(sig_path.read_text(encoding="utf-8"))
    assert sig["schema"] == "fde.bundle.sig/v1"
    assert sig["zip_sha256"] == d["zip_sha256"]
    assert sig["mac"] == d["mac"] and sig["at"] == d["at"]
    # 不得把 key 内容写进签名文件
    assert KEY_BYTES.strip() not in sig_path.read_bytes()

    # 带 key 校验：签名通过
    v = world.hive("fde", "bundle", "verify", str(zp), "--key-file", KEY_REL,
                   "--json", check=False)
    assert v.returncode == 0, v.stdout + v.stderr
    vd = json.loads(v.stdout)
    assert vd["schema"] == "fde.bundle.verify/v1"
    assert vd["ok"] is True and vd["sig_checked"] is True and vd["sig_ok"] is True
    assert vd["sig_present"] is True

    # 不带 key：兼容既有 manifest 校验，不校验签名
    v2 = world.hive("fde", "bundle", "verify", str(zp), "--json", check=False)
    assert v2.returncode == 0, v2.stdout + v2.stderr
    v2d = json.loads(v2.stdout)
    assert v2d["ok"] is True and v2d["sig_checked"] is False

    # 文本输出
    vt = world.hive("fde", "bundle", "verify", str(zp), "--key-file", KEY_REL,
                    check=False)
    assert vt.returncode == 0
    assert "通过" in vt.stdout and "签名" in vt.stdout


def test_bundle_verify_rejects_tampered_zip_and_sig(world):
    _setup(world, "g-t")
    zp = _make_bundle(world, "g-t")
    assert _sign(world, zp).returncode == 0
    sig_path = Path(str(zp) + ".sig.json")
    orig_sig = sig_path.read_text(encoding="utf-8")

    # 1) 整包被替换（重打一个不同的 zip 覆盖同名文件）：manifest 自洽但签名 sha 不符
    zp2 = _make_bundle(world, "g-t", "other.zip")
    zp.write_bytes(zp2.read_bytes())
    v = world.hive("fde", "bundle", "verify", str(zp), "--key-file", KEY_REL,
                   "--json", check=False)
    assert v.returncode == 1, v.stdout + v.stderr
    vd = json.loads(v.stdout)
    assert vd["ok"] is False and vd["sig_checked"] is True and vd["sig_ok"] is False
    assert "sha256" in vd["sig_reason"]

    # 2) 恢复原包，篡改签名 mac → MAC 不过
    _setup_again = _make_bundle(world, "g-t", "fresh.zip")
    zp.write_bytes(_setup_again.read_bytes())
    assert _sign(world, zp).returncode == 0
    sig = json.loads(sig_path.read_text(encoding="utf-8"))
    sig["mac"] = ("0" if sig["mac"][0] != "0" else "1") + sig["mac"][1:]
    sig_path.write_text(json.dumps(sig, ensure_ascii=False), encoding="utf-8")
    v2 = world.hive("fde", "bundle", "verify", str(zp), "--key-file", KEY_REL,
                    "--json", check=False)
    assert v2.returncode == 1, v2.stdout + v2.stderr
    v2d = json.loads(v2.stdout)
    assert v2d["ok"] is False and v2d["sig_ok"] is False
    assert "MAC" in v2d["sig_reason"] or "mac" in v2d["sig_reason"]

    # 3) 篡改签名文件为坏 JSON → 验签失败 exit 1
    sig_path.write_text("{not json", encoding="utf-8")
    v3 = world.hive("fde", "bundle", "verify", str(zp), "--key-file", KEY_REL,
                    "--json", check=False)
    assert v3.returncode == 1
    v3d = json.loads(v3.stdout)
    assert v3d["ok"] is False and v3d["sig_ok"] is False and v3d["sig_reason"]

    # 4) 用错 key 验签 → MAC 不过
    sig_path.write_text(orig_sig, encoding="utf-8")
    _write(world.hive1 / "proofs" / "wrong.key", b"some-other-key\n")
    v4 = world.hive("fde", "bundle", "verify", str(zp), "--key-file",
                    "proofs/wrong.key", "--json", check=False)
    assert v4.returncode == 1
    v4d = json.loads(v4.stdout)
    assert v4d["ok"] is False and v4d["sig_ok"] is False


def test_bundle_verify_old_unsigned_bundle_with_key_is_compatible(world):
    _setup(world, "g-o")
    zp = _make_bundle(world, "g-o")
    # 旧交付包：没有 .sig.json，给 key 也只走既有 manifest 校验
    v = world.hive("fde", "bundle", "verify", str(zp), "--key-file", KEY_REL,
                   "--json", check=False)
    assert v.returncode == 0, v.stdout + v.stderr
    d = json.loads(v.stdout)
    assert d["ok"] is True and d["sig_present"] is False and d["sig_checked"] is False


def test_bundle_sign_errors(world):
    _setup(world, "g-e")
    zp = _make_bundle(world, "g-e")
    # 缺 --key-file
    r1 = world.hive("fde", "bundle", "sign", str(zp), check=False)
    assert r1.returncode != 0 and "key" in (r1.stdout + r1.stderr).lower()
    # key 文件不存在
    r2 = world.hive("fde", "bundle", "sign", str(zp), "--key-file",
                    "proofs/nope.key", check=False)
    assert r2.returncode != 0
    # 压缩包不存在
    r3 = world.hive("fde", "bundle", "sign", str(world.root / "nope.zip"),
                    "--key-file", KEY_REL, check=False)
    assert r3.returncode != 0
    assert not Path(str(world.root / "nope.zip") + ".sig.json").exists()
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布就绪总检：scripts/release_check.py（T-1713）。

一条命令汇总检查：hive 版本（VERSION / pyproject / CHANGELOG）、可选额外仓版本
（--repo name=dir:version）、FDE 治理（fde_check --strict + fde-v* checklist）、
seed（make_seed --verify + seed_audit --strict）与多远端状态（hive remotes status）。

用法：
    python scripts/release_check.py --dir . [--version 0.17.01] [--json]
        [--repo name=dir:version ...] [--skip-seed] [--skip-remotes] [--skip-fde]

输出 schema ``hive.release.check/v1``：
    {"schema": "hive.release.check/v1", "ok": bool, "version": str,
     "checks": [{"key": str, "ok": bool, "detail": str}]}

* 关键项失败（ok=False）→ exit 1；
* ``--skip-*`` 对应检查记为 skipped（ok=True）；
* 远端状态查询遇网络失败不误判（记为 ok=True 并在 detail 说明已忽略）；
* 纯标准库，Windows / FreeBSD / Linux / macOS 可用。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCHEMA = "hive.release.check/v1"
HIVE_VERSION_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.M)
PYPROJECT_VERSION_RE = re.compile(r'^version\s*=\s*["\']([^"\']+)["\']', re.M)
CHANGELOG_RE = re.compile(r"^##\s+(\d+\.\d+\.\d+)", re.M)
VERSION_SHAPE_RE = re.compile(r"^(\d+)\.(\d{1,2})\.(\d{1,2})$")


def _check(checks: list[dict], key: str, ok: bool, detail: str) -> None:
    checks.append({"key": str(key), "ok": bool(ok), "detail": str(detail)})


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _tail(text: str, limit: int = 240) -> str:
    rows = [ln.strip() for ln in str(text or "").replace("\r\n", "\n").splitlines()
            if ln.strip()]
    out = " | ".join(rows[-3:]) if rows else ""
    return out if len(out) <= limit else out[-limit:]


def _run(cmd: list[str], cwd: Path | None = None,
         timeout: float = 180.0) -> tuple[int, str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout:g}s"
    except OSError as exc:
        return 127, "", str(exc)


def hive_version(repo: Path) -> tuple[str, str]:
    path = repo / "hive.py"
    if not path.is_file():
        return "", "缺少 hive.py"
    m = HIVE_VERSION_RE.search(_read_text(path))
    if not m:
        return "", "hive.py 中找不到 VERSION = \"...\""
    return m.group(1).strip(), ""


def pyproject_version(repo: Path) -> tuple[str, str]:
    path = repo / "pyproject.toml"
    if not path.is_file():
        return "", "缺少 pyproject.toml"
    text = _read_text(path)
    try:
        import tomllib  # type: ignore
        data = tomllib.loads(text)
        project = data.get("project") if isinstance(data, dict) else None
        if isinstance(project, dict) and project.get("version"):
            return str(project["version"]).strip(), ""
    except Exception:  # noqa: BLE001 - 退回正则，兼容无 tomllib 的旧解释器或坏 TOML
        pass
    m = PYPROJECT_VERSION_RE.search(text)
    if m:
        return m.group(1).strip(), ""
    return "", "pyproject.toml 中找不到 version"


def changelog_version(repo: Path) -> tuple[str, str]:
    path = repo / "CHANGELOG.md"
    if not path.is_file():
        return "", "缺少 CHANGELOG.md"
    m = CHANGELOG_RE.search(_read_text(path))
    if not m:
        return "", "CHANGELOG.md 顶部找不到正式版本标题（## X.Y.Z）"
    return m.group(1).strip(), ""


def _norm_version(v: str) -> str:
    """比较用归一化：0.7.1-rc1 与 PEP 440 的 0.7.1rc1 视为同一版本。"""
    out = str(v or "").strip().lower()
    out = re.sub(r"[-.]?(rc|alpha|beta|a|b)\.?(\d+)$", r"\1\2", out)
    return out


def _detect_repo_version(repo: Path) -> tuple[str, str, str]:
    """返回 (version, source, error)。依次尝试 hive.py / pyproject / VERSION / package.json。"""
    if not repo.is_dir():
        return "", "", f"目录不存在：{repo}"
    hp = repo / "hive.py"
    if hp.is_file():
        m = HIVE_VERSION_RE.search(_read_text(hp))
        if m:
            return m.group(1).strip(), "hive.py", ""
    pp = repo / "pyproject.toml"
    if pp.is_file():
        ver, err = pyproject_version(repo)
        if ver:
            return ver, "pyproject.toml", ""
    vp = repo / "VERSION"
    if vp.is_file():
        ver = _read_text(vp).strip().splitlines()[0].strip() if vp.stat().st_size else ""
        if ver:
            return ver, "VERSION", ""
    pj = repo / "package.json"
    if pj.is_file():
        try:
            data = json.loads(_read_text(pj))
            if isinstance(data, dict) and data.get("version"):
                return str(data["version"]).strip(), "package.json", ""
        except Exception:  # noqa: BLE001
            pass
    return "", "", "找不到版本声明（hive.py / pyproject.toml / VERSION / package.json）"


def parse_repo_spec(spec: str) -> tuple[str, Path, str]:
    """解析 name=dir:version（Windows 盘符冒号通过 rsplit 兼容）。"""
    text = str(spec or "")
    if "=" not in text:
        raise ValueError("缺少 '='（格式 name=dir:version）")
    name, rest = text.split("=", 1)
    if ":" not in rest:
        raise ValueError("缺少 ':version'（格式 name=dir:version）")
    dir_str, expected = rest.rsplit(":", 1)
    name, dir_str, expected = name.strip(), dir_str.strip(), expected.strip()
    if not name or not dir_str or not expected:
        raise ValueError("name / dir / version 均不能为空（格式 name=dir:version）")
    return name, Path(dir_str).expanduser(), expected


def _script_for(repo: Path, name: str) -> Path:
    target = repo / "scripts" / name
    if target.is_file():
        return target
    return Path(__file__).resolve().parent / name


def check_fde(repo: Path, checks: list[dict]) -> None:
    script = _script_for(repo, "fde_check.py")
    if not script.is_file():
        _check(checks, "fde_strict", False, "找不到 scripts/fde_check.py")
    else:
        rc, out, err = _run([sys.executable, str(script), "--dir", str(repo), "--strict"],
                            cwd=repo, timeout=240.0)
        detail = _tail(out) or _tail(err)
        _check(checks, "fde_strict", rc == 0,
               f"fde_check --strict exit={rc}" + (f"：{detail}" if detail else ""))

    discovery = repo / "discovery"
    groups = sorted(p.stem for p in discovery.glob("fde-v*.md")) if discovery.is_dir() else []
    groups = [g for g in groups if re.fullmatch(r"fde-v\d+", g)]
    if not groups:
        _check(checks, "fde_checklists", True, "未发现 fde-v* Discovery 组")
        return
    hive_py = repo / "hive.py"
    if not hive_py.is_file():
        hive_py = Path(__file__).resolve().parents[1] / "hive.py"
    failed: list[str] = []
    passed = 0
    for group in groups:
        rc, out, err = _run(
            [sys.executable, str(hive_py), "--dir", str(repo), "fde", "checklist",
             group, "--json"], cwd=repo, timeout=120.0)
        ok = rc == 0
        info = ""
        try:
            data = json.loads(out[out.find("{"):]) if "{" in out else {}
            ok = ok and data.get("ok") is True
            bad = [it.get("key") for it in (data.get("items") or [])
                   if it.get("level") != "pass"]
            info = ",".join(str(x) for x in bad if x)
        except Exception:  # noqa: BLE001
            ok = False
            info = _tail(out) or _tail(err)
        if ok:
            passed += 1
        else:
            failed.append(f"{group}({info or f'exit={rc}'})")
    if failed:
        _check(checks, "fde_checklists", False,
               f"{passed}/{len(groups)} 通过；未通过：" + "; ".join(failed))
    else:
        _check(checks, "fde_checklists", True,
               f"{passed}/{len(groups)} 组全部通过（{groups[0]}~{groups[-1]}）")


def check_seed(repo: Path, checks: list[dict]) -> None:
    make_seed = _script_for(repo, "make_seed.py")
    seed_audit = _script_for(repo, "seed_audit.py")
    if not make_seed.is_file():
        _check(checks, "seed_build", False, "找不到 scripts/make_seed.py")
        _check(checks, "seed_audit", False, "seed 未构建，未执行审计")
        return
    with tempfile.TemporaryDirectory(prefix="hive-release-check-") as td:
        seed_dir = Path(td) / "seed"
        rc, out, err = _run(
            [sys.executable, str(make_seed), "--repo", str(repo), "--out", str(seed_dir),
             "--format", "dir", "--verify", "--json"], cwd=repo, timeout=240.0)
        ok_build = rc == 0
        detail = _tail(out) or _tail(err)
        try:
            data = json.loads(out[out.find("{"):]) if "{" in out else {}
            if data.get("ok") is False:
                ok_build = False
            if data:
                detail = f"files={data.get('total_files', data.get('file_count', '?'))}"
        except Exception:  # noqa: BLE001
            pass
        _check(checks, "seed_build", ok_build,
               f"make_seed --verify exit={rc}" + (f"：{detail}" if detail else ""))
        if not ok_build or not seed_audit.is_file():
            _check(checks, "seed_audit", False,
                   "未找到 scripts/seed_audit.py" if not seed_audit.is_file() else "seed 构建失败，未执行审计")
            return
        rc2, out2, err2 = _run(
            [sys.executable, str(seed_audit), "--dir", str(seed_dir), "--strict", "--json"],
            cwd=repo, timeout=180.0)
        ok_audit = rc2 == 0
        detail2 = _tail(out2) or _tail(err2)
        try:
            d2 = json.loads(out2[out2.find("{"):]) if "{" in out2 else {}
            if d2:
                ok_audit = ok_audit and d2.get("ok") is True
                detail2 = f"checked={d2.get('checked', '?')} errors={len([i for i in (d2.get('issues') or []) if i.get('severity') == 'error'])}"
        except Exception:  # noqa: BLE001
            pass
        _check(checks, "seed_audit", ok_audit,
               f"seed_audit --strict exit={rc2}" + (f"：{detail2}" if detail2 else ""))


def check_remotes(repo: Path, checks: list[dict]) -> None:
    hive_py = repo / "hive.py"
    if not hive_py.is_file():
        hive_py = Path(__file__).resolve().parents[1] / "hive.py"
    timeout = 90.0
    try:
        timeout = float(os.environ.get("HIVE_RELEASE_REMOTES_TIMEOUT", "90") or 90)
    except ValueError:
        pass
    rc, out, err = _run(
        [sys.executable, str(hive_py), "--dir", str(repo), "remotes", "status", "--json"],
        cwd=repo, timeout=timeout)
    data = None
    if "{" in out:
        try:
            data = json.loads(out[out.find("{"):])
        except Exception:  # noqa: BLE001
            data = None
    if not isinstance(data, dict):
        # 命令失败/超时/非 JSON：不因网络或工具失败误判发布就绪
        _check(checks, "remotes", True,
               f"远端状态不可得，已忽略（exit={rc}）：{_tail(err) or _tail(out)}")
        return
    entries = data.get("remotes") if isinstance(data.get("remotes"), list) else []
    states = []
    bad = []
    net_errors = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        name = str(e.get("name") or "?")
        state = str(e.get("state") or "unknown")
        states.append(f"{name}:{state}")
        if state in ("behind", "diverged"):
            bad.append(f"{name}:{state}")
        elif state == "error":
            net_errors.append(name)
    extra = ""
    if net_errors:
        extra = f"；网络失败已忽略：{','.join(net_errors)}"
    if bad:
        _check(checks, "remotes", False, "远端未对齐：" + ",".join(bad) + extra)
    else:
        summary = ",".join(states) if states else "未配置 remote"
        _check(checks, "remotes", True, f"远端状态：{summary}{extra}")


def build_checks(repo: Path, *, version_arg: str | None = None,
                 repo_specs: list[tuple[str, Path, str]] | None = None,
                 skip_seed: bool = False, skip_remotes: bool = False,
                 skip_fde: bool = False) -> dict:
    checks: list[dict] = []
    ver, err = hive_version(repo)
    if not ver:
        _check(checks, "hive_version", False, err or "无法读取 hive 版本")
    else:
        shape_ok = bool(VERSION_SHAPE_RE.match(ver))
        _check(checks, "hive_version", shape_ok,
               f"VERSION={ver}" + ("" if shape_ok else "（格式非法，应 MAJOR.MINOR.PATCH 两位）"))

    pyv, pyerr = pyproject_version(repo)
    _check(checks, "pyproject_version", bool(ver and pyv and pyv == ver),
           f"pyproject={pyv or '?'} / hive.py={ver or '?'}" + (f"（{pyerr}）" if pyerr else ""))

    clv, clerr = changelog_version(repo)
    _check(checks, "changelog_latest", bool(ver and clv and clv == ver),
           f"CHANGELOG={clv or '?'} / hive.py={ver or '?'}" + (f"（{clerr}）" if clerr else ""))

    if version_arg:
        ok = bool(ver and _norm_version(ver) == _norm_version(version_arg))
        _check(checks, "expected_version", ok, f"期望 {version_arg} / 实际 {ver or '?'}")
    else:
        _check(checks, "expected_version", True, f"未指定 --version（使用 hive.py VERSION={ver or '?'}）")

    for name, rdir, expected in (repo_specs or []):
        got, source, rerr = _detect_repo_version(rdir)
        if not got:
            _check(checks, f"repo:{name}", False, f"{rdir}：{rerr}")
            continue
        ok = _norm_version(got) == _norm_version(expected)
        _check(checks, f"repo:{name}", ok,
               f"期望 {expected} / 实际 {got}（{source}）")

    if skip_fde:
        _check(checks, "fde_strict", True, "跳过（--skip-fde）")
        _check(checks, "fde_checklists", True, "跳过（--skip-fde）")
    else:
        check_fde(repo, checks)

    if skip_seed:
        _check(checks, "seed_build", True, "跳过（--skip-seed）")
        _check(checks, "seed_audit", True, "跳过（--skip-seed）")
    else:
        check_seed(repo, checks)

    if skip_remotes:
        _check(checks, "remotes", True, "跳过（--skip-remotes）")
    else:
        check_remotes(repo, checks)

    ok = all(c["ok"] for c in checks)
    return {"schema": SCHEMA, "ok": ok, "version": ver or "unknown", "checks": checks}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="release_check.py", description="发布就绪总检（hive.release.check/v1）")
    ap.add_argument("--dir", default=".", help="hive 仓库/协调仓目录（默认 .）")
    ap.add_argument("--version", default=None, help="期望的 hive 版本（如 0.17.01）")
    ap.add_argument("--repo", action="append", default=[], metavar="NAME=DIR:VERSION",
                    help="可选额外仓版本核对，可重复，如 hiveteam=/path/to/hiveteam:0.8.1")
    ap.add_argument("--json", action="store_true", help="输出 JSON（hive.release.check/v1）")
    ap.add_argument("--skip-seed", action="store_true", help="跳过 seed 构建与审计")
    ap.add_argument("--skip-remotes", action="store_true", help="跳过远端状态汇总")
    ap.add_argument("--skip-fde", action="store_true", help="跳过 FDE 巡检与检查组清单")
    args = ap.parse_args(argv)

    repo = Path(args.dir).expanduser().resolve()
    if not repo.is_dir():
        ap.error(f"--dir 不是目录：{args.dir}")
    if args.version is not None and not str(args.version).strip():
        ap.error("--version 不能为空")
    specs: list[tuple[str, Path, str]] = []
    for raw in args.repo or []:
        try:
            specs.append(parse_repo_spec(raw))
        except ValueError as exc:
            ap.error(f"非法 --repo 参数 {raw!r}：{exc}")

    result = build_checks(repo, version_arg=args.version, repo_specs=specs,
                          skip_seed=args.skip_seed, skip_remotes=args.skip_remotes,
                          skip_fde=args.skip_fde)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"发布就绪总检（{SCHEMA}）：version={result['version']} 结论："
              + ("全部通过" if result["ok"] else "未通过"))
        for c in result["checks"]:
            print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['key']} {c['detail']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

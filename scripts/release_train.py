#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布列车：每月 1 号全栈统一发版的固定动作（T-1792）。

一条命令跑「发布就绪总检」并落一份可追溯的月度发版记录：

  1. 调用 ``python scripts/release_check.py --dir <dir> --json ...``（或读 ``--check-json`` 离线结果）；
  2. 解析 ``hive.release.check/v1`` 的 ok / version / checks[]；
  3. 生成 ``<out>/<date>.md``：标题（发布列车 · <date>）、hive 版本、各仓版本表、逐项检查表
     （skipped 如实标 skipped）、总裁决（ok / 不 ok）、复现命令原文、跳过项说明；
  4. 退出码：ok → 0，非 ok → 1，参数/读取错误 → 2。

红线：脚本只读总检 + 写记录文档；**不做 git tag / push / 改任何版本文件**；纯标准库、跨平台。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = "hive.release.train/v1"
CHECK_SCHEMA = "hive.release.check/v1"

# docs/版本矩阵与发布说明-v0.8.md 口径（未传 --repo 时使用）
DEFAULT_MATRIX = [
    ("hive", "0.17.01", "协调仓与工具链（PATCH 两位固定格式）"),
    ("hiveteam", "0.8.1", "外网 Agent 网关与任务面"),
    ("lightharness", "0.7.1-rc1（canonical 0.7.1rc1）", "运行框架与 Demo 工具链"),
    ("lightmem", "工具 0.2.1 / 产品服务 v2.4.1", "业务记忆系统（Lightmem）"),
]

DEFAULT_NOTE = (
    "其余三仓实仓版本与四仓远端对齐由维护者按本记录『复现命令』在 1-01 复跑核对。"
)


class TrainError(Exception):
    """参数 / 读取错误（exit 2）。"""


def default_date() -> str:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).date().isoformat()


def parse_repo_specs(specs):
    """解析 --repo NAME=DIR:VERSION 列表 → [(name, dir, version)]。"""
    rows = []
    for s in specs or []:
        if "=" not in s:
            raise TrainError(f"--repo 格式应为 NAME=DIR:VERSION，得到: {s!r}")
        name, rest = s.split("=", 1)
        if ":" not in rest:
            raise TrainError(f"--repo 缺少 :VERSION: {s!r}")
        d, ver = rest.rsplit(":", 1)
        if not name.strip() or not d.strip() or not ver.strip():
            raise TrainError(f"--repo 存在空字段: {s!r}")
        rows.append((name.strip(), d.strip(), ver.strip()))
    return rows


def classify_check(check: dict) -> str:
    """返回 通过 / 失败 / skipped。"""
    detail = str(check.get("detail", ""))
    if ("跳过" in detail) or ("skip" in detail.lower()):
        return "skipped"
    return "通过" if check.get("ok") else "失败"


def is_skipped(check: dict) -> bool:
    return classify_check(check) == "skipped"


def _validate_check_result(data) -> dict:
    if not isinstance(data, dict):
        raise TrainError("release_check JSON 必须是对象")
    if data.get("schema") != CHECK_SCHEMA:
        raise TrainError(f"release_check schema 不匹配: {data.get('schema')!r} != {CHECK_SCHEMA!r}")
    for key in ("ok", "version", "checks"):
        if key not in data:
            raise TrainError(f"release_check JSON 缺少字段: {key}")
    if not isinstance(data["checks"], list):
        raise TrainError("release_check JSON 的 checks 必须是列表")
    for c in data["checks"]:
        if not isinstance(c, dict) or not {"key", "ok", "detail"}.issubset(c.keys()):
            raise TrainError(f"release_check 检查项结构非法: {c!r}")
    return data


def build_record_markdown(check_result: dict, date: str, month: str,
                          repo_rows, repro_cmd: str, source: str) -> str:
    version = check_result.get("version", "unknown")
    ok = bool(check_result.get("ok"))
    checks = check_result.get("checks", [])
    lines = []
    lines.append(f"# 发布列车 · {date}")
    lines.append("")
    lines.append(f"- 发布月：`{month}`")
    lines.append(f"- hive 版本：`{version}`")
    lines.append(f"- 总裁决：**{'ok' if ok else '不 ok'}**")
    lines.append(f"- 数据来源：{source}")
    lines.append("- 记录生成：`scripts/release_train.py`（只读总检 + 写本记录；不做 git tag / push / 改版本文件）")
    lines.append("")
    lines.append("## 一、各仓版本表")
    lines.append("")
    if repo_rows:
        lines.append("| 仓 | 目录 | 版本 |")
        lines.append("|----|------|------|")
        for name, d, ver in repo_rows:
            lines.append(f"| `{name}` | `{d}` | `{ver}` |")
    else:
        lines.append("| 仓 | 版本 | 说明 |")
        lines.append("|----|------|------|")
        for name, ver, note in DEFAULT_MATRIX:
            lines.append(f"| {name} | `{ver}` | {note} |")
        lines.append("")
        lines.append(f"> 注：{DEFAULT_NOTE}")
    lines.append("")
    lines.append("## 二、逐项检查表")
    lines.append("")
    lines.append("| 检查项 | 状态 | ok | 说明 |")
    lines.append("|--------|------|----|------|")
    skipped = []
    for c in checks:
        status = classify_check(c)
        detail = str(c.get("detail", "")).replace("|", "\\|")
        lines.append(f"| `{c.get('key')}` | {status} | {'是' if c.get('ok') else '否'} | {detail} |")
        if status == "skipped":
            skipped.append(c)
    lines.append("")
    lines.append("## 三、总裁决")
    lines.append("")
    if ok:
        lines.append(f"**ok** —— {len(checks)} 项检查全部通过（其中 skipped {len(skipped)} 项，见下）。")
    else:
        fails = [c.get("key") for c in checks if classify_check(c) == "失败"]
        lines.append(f"**不 ok** —— 失败项：{', '.join(fails) if fails else '（见逐项检查表）'}。")
    lines.append("")
    lines.append("## 四、跳过项说明")
    lines.append("")
    if skipped:
        for c in skipped:
            lines.append(f"- `{c.get('key')}`：skipped —— {c.get('detail')}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 五、复现命令")
    lines.append("")
    lines.append("```sh")
    lines.append(repro_cmd)
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def _build_repro_cmd(dir_path: str, date: str, repos, args) -> str:
    parts = ["python", "scripts/release_check.py", "--dir", dir_path, "--json"]
    for name, d, ver in repos:
        parts.extend(["--repo", f"{name}={d}:{ver}"])
    if args.skip_seed:
        parts.append("--skip-seed")
    if args.skip_remotes:
        parts.append("--skip-remotes")
    if args.skip_fde:
        parts.append("--skip-fde")
    return " ".join(_quote_arg(p) for p in parts)


def _quote_arg(p: str) -> str:
    if p and re.search(r"\s", p):
        return json.dumps(p, ensure_ascii=False)
    return p


def _run_release_check(dir_path: Path, repos, args):
    script = dir_path / "scripts" / "release_check.py"
    if not script.is_file():
        raise TrainError(f"找不到 release_check.py: {script}")
    cmd = [sys.executable, str(script), "--dir", str(dir_path), "--json"]
    for name, d, ver in repos:
        cmd.extend(["--repo", f"{name}={d}:{ver}"])
    if args.skip_seed:
        cmd.append("--skip-seed")
    if args.skip_remotes:
        cmd.append("--skip-remotes")
    if args.skip_fde:
        cmd.append("--skip-fde")
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=600, env=env)
    except Exception as e:  # noqa: BLE001
        raise TrainError(f"调用 release_check 失败: {e}")
    out = (proc.stdout or "").strip()
    if not out:
        raise TrainError(f"release_check 无 JSON 输出（exit={proc.returncode}）: {(proc.stderr or '')[-400:]}")
    try:
        data = json.loads(out)
    except Exception as e:  # noqa: BLE001
        raise TrainError(f"release_check JSON 解析失败: {e}; stdout={out[:300]}")
    return data


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="发布列车：月度发版总检 + 记录生成（只读总检 + 写 md）")
    ap.add_argument("--dir", default=".", help="hive 仓目录（默认当前目录）")
    ap.add_argument("--date", default=None, help="发布日 YYYY-MM-DD（默认当天 UTC+8）")
    ap.add_argument("--month", default=None, help="发布月 YYYY-MM（默认取 date 年月；与 date 不一致则报错）")
    ap.add_argument("--repo", action="append", default=[], metavar="NAME=DIR:VERSION",
                    help="额外仓版本（可重复，原样透传 release_check.py --repo）")
    ap.add_argument("--out", default="docs/releases", help="记录输出目录（相对 --dir 或绝对路径，默认 docs/releases）")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ap.add_argument("--check-json", default=None, help="离线/测试用：直接读 release_check 的 JSON 而不真跑")
    ap.add_argument("--skip-seed", action="store_true", help="透传 release_check.py --skip-seed")
    ap.add_argument("--skip-remotes", action="store_true", help="透传 release_check.py --skip-remotes")
    ap.add_argument("--skip-fde", action="store_true", help="透传 release_check.py --skip-fde")
    args = ap.parse_args(argv)

    try:
        date = args.date or default_date()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            raise TrainError(f"--date 格式应为 YYYY-MM-DD，得到: {date!r}")
        month = args.month or date[:7]
        if not re.match(r"^\d{4}-\d{2}$", month):
            raise TrainError(f"--month 格式应为 YYYY-MM，得到: {month!r}")
        if month != date[:7]:
            raise TrainError(f"--month（{month}）与 --date（{date}）年月不一致")
        repo_rows = parse_repo_specs(args.repo)
        dir_path = Path(args.dir).resolve()
        if args.check_json:
            p = Path(args.check_json)
            if not p.is_file():
                raise TrainError(f"--check-json 文件不存在: {p}")
            try:
                check_result = _validate_check_result(json.loads(p.read_text(encoding="utf-8")))
            except TrainError:
                raise
            except Exception as e:  # noqa: BLE001
                raise TrainError(f"--check-json 解析失败: {e}")
            repro_cmd = f"python scripts/release_train.py --dir . --date {date} --check-json {args.check_json}"
            source = f"离线 `--check-json`（{args.check_json}）"
        else:
            check_result = _validate_check_result(_run_release_check(dir_path, repo_rows, args))
            repro_cmd = _build_repro_cmd(".", date, repo_rows, args)
            source = "实跑 `scripts/release_check.py`"
        md = build_record_markdown(check_result, date, month, repo_rows, repro_cmd, source)
        out_dir = Path(args.out)
        if not out_dir.is_absolute():
            out_dir = dir_path / out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        record_path = out_dir / f"{date}.md"
        record_path.write_text(md, encoding="utf-8", newline="\n")
        ok = bool(check_result.get("ok"))
        checks = check_result.get("checks", [])
        skipped_keys = [c.get("key") for c in checks if is_skipped(c)]
        summary = {
            "schema": SCHEMA,
            "ok": ok,
            "date": date,
            "month": month,
            "version": check_result.get("version", "unknown"),
            "record": str(record_path),
            "checks_total": len(checks),
            "skipped": skipped_keys,
            "exit_code": 0 if ok else 1,
        }
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"[发布列车] {date} 记录已生成: {record_path}")
            print(f"  hive 版本={summary['version']} 检查项={summary['checks_total']} skipped={skipped_keys}")
            print(f"  总裁决: {'ok' if ok else '不 ok'} (exit {summary['exit_code']})")
        return 0 if ok else 1
    except TrainError as e:
        if args.json:
            print(json.dumps({"schema": SCHEMA, "ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
        else:
            print(f"[发布列车] 参数/读取错误: {e}")
        return 2
    except Exception as e:  # noqa: BLE001
        if args.json:
            print(json.dumps({"schema": SCHEMA, "ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False, indent=2))
        else:
            print(f"[发布列车] 参数/读取错误: {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())

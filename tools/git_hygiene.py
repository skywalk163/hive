#!/usr/bin/env python3
"""协调仓卫生工具（T-0737）：清掉没有 `.pack` 的孤儿 `.idx`。

背景：协调仓被十几台 agent 共享，`git gc` / 手工删 pack 被中断时会留下
「只有 .idx、没有同名 .pack」的残骸。`git count-objects -vH` 会一直告警
`no corresponding .pack`，部分 git 命令还会去读这堆坏索引（变慢或直接报错），
`git fsck` 的输出也被噪音淹没。

本工具的原则：**可预演、可回滚、不硬删**。
  * 默认 `--dry-run`：只列，不动文件；
  * `--apply`：把孤儿 `.idx` **移到** `.git/orphan-idx-backup-<ts>/`，
    输出里给出回滚命令（`mv` 回去即可），不删任何 `.pack`、不动 refs/工作区；
  * `--fsck`：顺带跑一次 `git fsck --connectivity-only`（带超时），只计数。

退出码：0 = 干净或已清理成功；1 = dry-run 时仍发现孤儿；2 = 用法/仓库错误。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

EXIT_OK = 0
EXIT_FOUND = 1
EXIT_USAGE = 2


def pack_dir(repo: Path) -> Path:
    """仓库的 `.git/objects/pack`（兼容 `--separate-git-dir` / 裸仓）。"""
    dotgit = repo / ".git"
    if dotgit.is_file():                      # worktree: .git 是个 gitdir 指针文件
        text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:"):
            gitdir = Path(text.split(":", 1)[1].strip())
            return (gitdir if gitdir.is_absolute() else repo / gitdir) / "objects" / "pack"
    return dotgit / "objects" / "pack"


def orphan_idxs(pack: Path) -> list[Path]:
    """没有同名 `.pack` 的 `.idx`，按名字排序（输出稳定，便于对拍）。"""
    if not pack.is_dir():
        return []
    out = []
    for idx in sorted(pack.glob("*.idx")):
        if not idx.with_suffix(".pack").exists():
            out.append(idx)
    return out


def run_fsck(repo: Path, timeout: float = 300.0) -> dict:
    """`git fsck --connectivity-only`，只统计不判死；超时/失败原样报出来。"""
    t = time.perf_counter()
    try:
        p = subprocess.run(["git", "fsck", "--connectivity-only", "--no-progress"],
                           cwd=str(repo), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": f"fsck 超时（>{timeout:.0f}s）",
                "duration_s": round(time.perf_counter() - t, 1)}
    text = (p.stdout or "") + (p.stderr or "")
    bad = [ln for ln in text.splitlines()
           if ln.strip() and not ln.startswith(("dangling ", "notice:"))]
    return {"ok": p.returncode == 0, "code": p.returncode,
            "errors": len(bad), "head": bad[:5],
            "duration_s": round(time.perf_counter() - t, 1)}


def quarantine(orphans: list[Path], pack: Path) -> Path:
    """把孤儿 idx 移到备份目录（同盘 mv，保留原字节），返回备份目录。"""
    dest = pack.parent.parent / f"orphan-idx-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    dest.mkdir(parents=True, exist_ok=True)
    for idx in orphans:
        shutil.move(str(idx), str(dest / idx.name))
    return dest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="清掉没有 .pack 的孤儿 .idx（默认只预演，不删文件）")
    ap.add_argument("--repo", default=".", help="仓库路径（默认当前目录）")
    ap.add_argument("--apply", action="store_true",
                    help="真的把孤儿 .idx 移到 .git/orphan-idx-backup-<ts>/")
    ap.add_argument("--fsck", action="store_true",
                    help="顺带跑 git fsck --connectivity-only（只计数）")
    ap.add_argument("--fsck-timeout", type=float, default=300.0,
                    help="fsck 超时秒数（默认 300）")
    args = ap.parse_args(argv)

    repo = Path(args.repo).expanduser().resolve()
    if not (repo / ".git").exists():
        print(f"[hive-hygiene] {repo} 不是 git 仓库（没有 .git）", file=sys.stderr)
        return EXIT_USAGE

    pack = pack_dir(repo)
    orphans = orphan_idxs(pack)
    print(f"[hive-hygiene] pack 目录：{pack}")
    print(f"[hive-hygiene] 孤儿 .idx：{len(orphans)} 个")
    for idx in orphans:
        print(f"  - {idx.name}（缺 {idx.with_suffix('.pack').name}）")

    if args.fsck:
        info = run_fsck(repo, args.fsck_timeout)
        if info["ok"]:
            print(f"[hive-hygiene] fsck 通过（{info['duration_s']}s）")
        else:
            print(f"[hive-hygiene] fsck 未通过：{info.get('reason') or info.get('code')}"
                  f"，可疑行 {info.get('errors', 0)}", file=sys.stderr)
            for line in info.get("head") or []:
                print(f"    {line}", file=sys.stderr)

    if not orphans:
        print("[hive-hygiene] 干净：没有孤儿 .idx")
        return EXIT_OK

    if not args.apply:
        print("[hive-hygiene] 预演结束（加 --apply 才会移走这些文件）")
        return EXIT_FOUND

    dest = quarantine(orphans, pack)
    print(f"[hive-hygiene] 已移到 {dest}")
    print(f"[hive-hygiene] 回滚命令：mv \"{dest}\"/*.idx \"{pack}\"")
    left = orphan_idxs(pack)
    if left:
        print(f"[hive-hygiene] 仍有 {len(left)} 个孤儿 .idx 未清掉", file=sys.stderr)
        return EXIT_USAGE
    print("[hive-hygiene] 清理完成：pack 目录已无孤儿 .idx")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

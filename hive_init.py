#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hive init --fresh：清理维护者工作区运行数据，生成干净新用户系统（T-1606）。

被 ``hive.py --dir . init --fresh [--dry-run] [--force]`` 调用。

口径：
* 只清理「运行数据目录」里除模板（``*_template.md`` / ``.gitkeep``）之外的内容：
  tasks/results/inbox/drafts/discovery/plans/contracts/tenants/proofs/agents，
  以及 ``.hive/`` 下的运行缓存（不含 workspace.json）。
* 系统代码 / docs / tests / scripts / examples / windows 一律不动。
* 清理后重建空目录（带 .gitkeep），写 ``.hive/workspace.json``：
  ``{"schema": "hive.workspace/v1", "kind": "seed", "created_at": ..., "version": ...}``。
* 非空工作区默认只打印用法，不静默删除；确需清理必须显式 ``--force``。
* ``--dry-run`` 只列出将删除 / 保留的文件，不做任何写操作。
* 路径安全：只删当前工作区目录内、且不在 ``.git`` 里的普通文件/符号链接本身，
  拒绝仓库外路径与 ``.git``。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "hive.workspace/v1"
MARKER_REL = Path(".hive") / "workspace.json"

# 运行数据目录：fresh 时清理其中非模板文件（保留 *_template.md / .gitkeep）
LIVE_DATA_DIRS = (
    "tasks",
    "results",
    "inbox",
    "drafts",
    "discovery",
    "plans",
    "contracts",
    "tenants",
    "proofs",
    "agents",
)

# 运行目录里要保留的模板与占位文件
def is_preserved(name: str) -> bool:
    return name in (".gitkeep", "_template.md") or name.endswith("_template.md")


def _is_within(root: Path, p: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _safe_target(root: Path, p: Path) -> bool:
    """目标必须是 root 内部、非 root 本身、路径里不含 .git 段。

    符号链接按「链接所在目录」判定边界（只删链接本身，不跟随到目标），
    避免指向仓外的链接被拒绝或误删目标文件。
    """
    root = root.resolve()
    if p.is_symlink():
        try:
            rel_parent = p.parent.resolve().relative_to(root)
        except ValueError:
            return False
        return ".git" not in rel_parent.parts and p.name != ".git"
    if p.resolve() == root:
        return False
    if not _is_within(root, p):
        return False
    try:
        rel_parts = p.resolve().relative_to(root).parts
    except ValueError:
        return False
    if ".git" in p.relative_to(root).parts or ".git" in rel_parts:
        return False
    return True


def _iter_files(directory: Path, root: Path):
    """递归列目录下普通文件（含符号链接），不跟随符号链接目录。"""
    out = []
    if not directory.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        # 不进入 .git（防御：数据目录里不应有 .git，有也不碰）
        dirnames[:] = sorted(n for n in dirnames if n != ".git")
        for fn in sorted(filenames):
            out.append(Path(dirpath) / fn)
    return out


def scan(root: Path):
    """扫描工作区：返回 (将删除文件 list[rel], 将保留模板 list[rel], live 计数 dict)。"""
    root = Path(root).resolve()
    to_delete: list[Path] = []
    kept: list[Path] = []
    counts: dict[str, int] = {}
    for dname in LIVE_DATA_DIRS:
        d = root / dname
        files = _iter_files(d, root)
        live = 0
        for p in files:
            rel = p.relative_to(root)
            if is_preserved(p.name):
                kept.append(rel)
            else:
                to_delete.append(rel)
                live += 1
        counts[dname] = live
    # .hive 运行缓存：除 workspace.json 外的文件都清掉
    hive_run = root / ".hive"
    for p in _iter_files(hive_run, root):
        rel = p.relative_to(root)
        if rel == MARKER_REL:
            continue
        to_delete.append(rel)
    to_delete.sort(key=lambda x: x.as_posix())
    kept.sort(key=lambda x: x.as_posix())
    return to_delete, kept, counts


def read_marker(root: Path):
    p = Path(root) / MARKER_REL
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return None


def write_marker(root: Path, version: str = "") -> dict:
    root = Path(root).resolve()
    p = root / MARKER_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    old = read_marker(root) or {}
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    data = {
        "schema": SCHEMA,
        "kind": "seed",
        "created_at": old.get("created_at") or now,
        "version": version or old.get("version") or "",
    }
    if old:
        data["updated_at"] = now
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")
    return data


def _git_commit_if_dirty(root: Path, msg: str) -> bool:
    """有 git 仓且 git 可用时，把 fresh 结果提交为一个本地 commit（不 push）。"""
    if not (root / ".git").exists():
        return False
    try:
        subprocess.run(["git", "-C", str(root), "add", "-A"],
                       capture_output=True, text=True, check=False)
        r = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--quiet"],
                           capture_output=True, text=True, check=False)
        if r.returncode == 0:
            return False
        subprocess.run(
            ["git", "-C", str(root),
             "-c", "user.name=hive-worker", "-c", "user.email=hive@localhost",
             "commit", "-q", "-m", msg],
            capture_output=True, text=True, check=False)
        return True
    except OSError:
        return False


def fresh_init(root, version: str = "", dry_run: bool = False,
               force: bool = False, out=None) -> int:
    """执行 init --fresh；返回进程退出码。"""
    out = out or sys.stdout
    root = Path(root).expanduser().resolve()
    if root.name == ".git" or str(root) == root.anchor:
        print(f"[fresh] 拒绝：工作区路径不合法: {root}", file=sys.stderr)
        return 2

    if not root.exists():
        if dry_run:
            print(f"[fresh][dry-run] 工作区不存在，将新建: {root}", file=out)
            return 0
        root.mkdir(parents=True, exist_ok=True)

    to_delete, kept, counts = scan(root)
    total_live = sum(counts.values())
    clean = total_live == 0 and not to_delete

    if dry_run:
        print(f"[fresh][dry-run] 工作区: {root}", file=out)
        print(f"[fresh][dry-run] 将删除 {len(to_delete)} 个文件：", file=out)
        for rel in to_delete:
            print(f"  - {rel.as_posix()}", file=out)
        print(f"[fresh][dry-run] 将保留 {len(kept)} 个模板/占位文件：", file=out)
        for rel in kept:
            print(f"  + {rel.as_posix()}", file=out)
        print("[fresh][dry-run] 系统代码 / docs / tests / scripts / examples / windows 不动。",
              file=out)
        if to_delete and not force:
            print("[fresh][dry-run] 注意：非空工作区真正清理需加 --force。", file=out)
        return 0

    if clean:
        # 已干净工作区：幂等，补齐空目录与 marker
        _rebuild_dirs(root)
        data = write_marker(root, version)
        print(f"[fresh] 已是干净工作区（幂等）：{root}", file=out)
        print(f"[fresh] 工作区身份: kind={data['kind']} marker=.hive/workspace.json",
              file=out)
        return 0

    if not force:
        print(f"[fresh] 工作区非空：运行数据 {total_live} 个文件、.hive 缓存 {len(to_delete) - total_live} 个。",
              file=out)
        print("[fresh] 未做任何修改。用法：", file=out)
        print("  hive.py --dir <dir> init --fresh --dry-run   # 先看会删/保留什么", file=out)
        print("  hive.py --dir <dir> init --fresh --force     # 确认清理，得到干净新用户系统",
              file=out)
        print("[fresh] 提示：只想保留现有任务/结果请勿使用 --fresh；"
              "升级系统代码请用 scripts/upgrade_from_seed.py。", file=out)
        return 1

    removed = 0
    for rel in to_delete:
        p = root / rel
        if not _safe_target(root, p):
            print(f"[fresh] 拒绝删除越界/受保护路径: {rel.as_posix()}", file=sys.stderr)
            return 2
        try:
            if p.is_symlink() or p.is_file():
                p.unlink()
                removed += 1
        except FileNotFoundError:
            pass
    # 删掉数据目录里清理后留下的空子目录（保留数据根目录本身）
    for dname in LIVE_DATA_DIRS:
        d = root / dname
        if not d.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(d, topdown=False, followlinks=False):
            dp = Path(dirpath)
            if dp == d or dp.name == ".git":
                continue
            try:
                if not any(dp.iterdir()):
                    dp.rmdir()
            except OSError:
                pass
    _rebuild_dirs(root)
    data = write_marker(root, version)
    committed = _git_commit_if_dirty(root, "hive: init --fresh")
    print(f"[fresh] 已清理 {removed} 个运行数据文件，重建空目录，写入 .hive/workspace.json",
          file=out)
    print(f"[fresh] 工作区身份: kind={data['kind']} version={data['version'] or '-'} "
          f"git_commit={'yes' if committed else 'no'}", file=out)
    print("[fresh] 下一步: python3 hive.py --dir . status --json  /  python3 hive.py --dir . doctor",
          file=out)
    return 0


def _rebuild_dirs(root: Path) -> None:
    for dname in LIVE_DATA_DIRS:
        d = Path(root) / dname
        d.mkdir(parents=True, exist_ok=True)
        gk = d / ".gitkeep"
        if not gk.exists():
            try:
                gk.touch()
            except OSError:
                pass

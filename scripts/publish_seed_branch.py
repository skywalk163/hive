#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""干净 seed 分支发布：scripts/publish_seed_branch.py（T-1608）。

基于 ``scripts/make_seed.py`` 的干净 seed 产物，在隔离临时 git 仓里构建
**孤儿 ``seed`` 分支**（单提交、无父提交、只含系统文件与模板），校验树中
无 live 任务卡 / results / inbox / 密钥后，把该分支提交到当前仓
``refs/heads/<branch>``（本地 ref，**不自动 push 远端**）。

用法：
    python scripts/publish_seed_branch.py [--repo .] [--branch seed]
                                          [--out-worktree DIR] [--dry-run] [--json]

口径：
* 默认在临时目录构建，不碰当前仓工作区/HEAD；重复运行同一源码得到同一 commit（幂等）。
* ``--out-worktree DIR``：把孤儿分支的检出（含 .git）保留在指定目录（必须不存在或为空）。
* ``--dry-run``：只构建 + 校验 + 打印摘要，不更新任何 ref。
* 通过后由用户自行：``git push origin seed`` / ``git clone -b seed <url>``。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import make_seed  # noqa: E402

DEFAULT_BRANCH = "seed"
COMMIT_MESSAGE = "hive: clean seed"
# 固定提交身份与时间，保证同一 seed 内容多次构建得到同一个 commit（幂等/可复现）
GIT_ENV = {
    "GIT_AUTHOR_NAME": "hive-seed",
    "GIT_AUTHOR_EMAIL": "seed@hive.local",
    "GIT_COMMITTER_NAME": "hive-seed",
    "GIT_COMMITTER_EMAIL": "seed@hive.local",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00 +0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00 +0000",
}


class PublishError(RuntimeError):
    pass


def _git(repo: Path, *args, check: bool = True, env_extra: dict | None = None):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if env_extra:
        env.update(env_extra)
    r = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env,
    )
    if check and r.returncode != 0:
        raise PublishError(
            f"git {' '.join(args)} 失败（code={r.returncode}）: "
            f"{(r.stderr or r.stdout).strip()[:500]}")
    return r


def _run_git_init(repo: Path, branch: str) -> None:
    _git(repo, "init", "-q", "-b", branch)


def audit_tree_files(paths: list[str]) -> list[dict]:
    """对 ``git ls-tree`` 列出的 seed 树路径做泄漏检查（不含正文，正文由 verify_seed 校验）。"""
    issues: list[dict] = []
    for rel in paths:
        p = Path(rel)
        parts = p.parts
        if not parts:
            continue
        name = parts[-1]
        is_example_area = parts[0] in ("examples", "docs", "tests")
        if make_seed.LIVE_CARD_RE.match(name) and not is_example_area:
            issues.append({"path": rel, "code": "live_task_card",
                           "detail": f"seed 分支树中发现 live 任务卡文件名（{name}）"})
        if parts[0] in make_seed.LIVE_DATA_DIRS and not make_seed._is_preserved_in_live_dir(name):
            issues.append({"path": rel, "code": "live_data_file",
                           "detail": f"数据目录 {parts[0]}/ 中存在非模板文件"})
        if name == ".hive" or parts[0] == ".hive":
            issues.append({"path": rel, "code": "hive_runtime_data",
                           "detail": "seed 分支树中不应包含 .hive 运行数据"})
        if make_seed.SECRET_NAME_RE.match(name):
            issues.append({"path": rel, "code": "secret_filename",
                           "detail": f"疑似密钥/token 文件名（{name}）"})
    return issues


def _select_out_worktree(out_worktree: Path | None, tmp_root: Path) -> tuple[Path, bool]:
    """返回 (构建目录, 是否为临时目录)。"""
    if out_worktree is None:
        return tmp_root / "seed-branch", True
    ow = Path(out_worktree).expanduser().resolve()
    if ow.exists():
        if not ow.is_dir():
            raise PublishError(f"--out-worktree 是文件：{ow}")
        if any(ow.iterdir()):
            raise PublishError(f"--out-worktree 目录非空，拒绝覆盖：{ow}")
    ow.parent.mkdir(parents=True, exist_ok=True)
    return ow, False


def publish_seed_branch(repo: Path, branch: str = DEFAULT_BRANCH,
                        out_worktree: Path | None = None,
                        dry_run: bool = False) -> dict:
    repo = Path(repo).expanduser().resolve()
    if not (repo / "hive.py").is_file() and not (repo / ".git").exists():
        raise PublishError(f"--repo 不是 hive 系统仓：{repo}")
    if not branch or branch.startswith("-") or any(c in branch for c in " ~^:?*[\\"):
        raise PublishError(f"非法分支名：{branch!r}")

    is_git = (repo / ".git").exists()
    if is_git:
        cur = _git(repo, "branch", "--show-current", check=False).stdout.strip()
        if cur == branch:
            raise PublishError(
                f"当前仓正检出 {branch} 分支，拒绝原地替换其 ref；"
                f"请切回 main 后重试，或使用 --out-worktree 另行导出")

    tmp_root = Path(tempfile.mkdtemp(prefix="hive-seed-branch-"))
    keep_tmp = False
    try:
        build_dir, is_tmp = _select_out_worktree(out_worktree, tmp_root)
        keep_tmp = not is_tmp
        # 1) 基于 make_seed 构建干净 seed，并做完整 verify（manifest/live/secret）
        seed_res = make_seed.build_seed(repo, build_dir, fmt="dir", verify=True)
        if not seed_res.get("ok"):
            issues = (seed_res.get("verify") or {}).get("issues") or []
            return {
                "ok": False,
                "repo": str(repo),
                "branch": branch,
                "dry_run": bool(dry_run),
                "issues": issues,
                "error": "seed verify 失败",
            }
        # 2) 在 seed 目录里建孤儿分支单提交
        _run_git_init(build_dir, branch)
        # seed 目录里已只含应分发文件；强制 add，避免受仓内 .gitignore 影响漏掉 .gitkeep 等
        _git(build_dir, "add", "-A", "-f")
        env_extra = dict(GIT_ENV)
        # 先写 tree，再用 commit-tree 确保无父提交（真正孤儿）
        tree = _git(build_dir, "write-tree", env_extra=env_extra).stdout.strip()
        commit = _git(build_dir, "commit-tree", tree, "-m", COMMIT_MESSAGE,
                      env_extra=env_extra).stdout.strip()
        _git(build_dir, "update-ref", f"refs/heads/{branch}", commit)
        _git(build_dir, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        _git(build_dir, "reset", "-q", "--hard", commit)
        # 3) 断言孤儿 + 树内容审计
        parents = _git(build_dir, "rev-list", "--parents", "-n", "1", commit).stdout.split()
        if len(parents) != 1:
            raise PublishError(f"内部错误：{branch} 不是孤儿单提交（parents={parents[1:]}）")
        tree_paths = [ln for ln in _git(
            build_dir, "-c", "core.quotepath=false",
            "ls-tree", "-r", "--name-only", commit).stdout.splitlines() if ln.strip()]
        issues = audit_tree_files(tree_paths)
        if issues:
            return {
                "ok": False,
                "repo": str(repo),
                "branch": branch,
                "dry_run": bool(dry_run),
                "issues": issues,
                "error": "seed 分支树审计失败",
            }
        manifest_files = [e["path"] for e in json.loads(
            (build_dir / make_seed.MANIFEST_NAME).read_text(encoding="utf-8")).get("files", [])]
        if sorted(tree_paths) != sorted(manifest_files + [make_seed.MANIFEST_NAME]):
            raise PublishError("seed 分支树与 seed-manifest.json 文件清单不一致")

        changed = True
        ref_name = f"refs/heads/{branch}"
        existing = _git(repo, "rev-parse", "--verify", "--quiet", ref_name, check=False)
        old_commit = existing.stdout.strip() if existing.returncode == 0 else ""
        old_tree = ""
        if old_commit:
            tr = _git(repo, "rev-parse", f"{ref_name}^{{tree}}", check=False)
            old_tree = tr.stdout.strip() if tr.returncode == 0 else ""
        if old_tree and old_tree == tree:
            changed = False  # 幂等：同一树，无需更新 ref
        elif not dry_run and is_git:
            # 把临时仓的孤儿提交对象取进当前仓，并更新本地 refs/heads/<branch>（不 push）
            _git(repo, "fetch", "-q", "--no-tags", str(build_dir),
                 f"+refs/heads/{branch}:{ref_name}")
            after = _git(repo, "rev-parse", ref_name).stdout.strip()
            if after != commit:
                raise PublishError(f"更新 {ref_name} 失败：期望 {commit}，得到 {after}")
        return {
            "ok": True,
            "repo": str(repo),
            "branch": branch,
            "commit": commit,
            "tree": tree,
            "old_commit": old_commit,
            "changed": bool(changed and not dry_run),
            "would_change": bool(changed),
            "dry_run": bool(dry_run),
            "files": len(tree_paths),
            "total_bytes": seed_res.get("total_bytes"),
            "hive_version": seed_res.get("hive_version"),
            "orphan": True,
            "verified": True,
            "out_worktree": str(build_dir) if not is_tmp else "",
            "hints": [
                f"git push origin {branch}",
                f"git clone -b {branch} <repo-url> <dest>",
            ],
        }
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp_root, ignore_errors=True)
        else:
            shutil.rmtree(tmp_root, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="构建并发布干净孤儿 seed 分支（不自动 push）")
    ap.add_argument("--repo", default=str(SCRIPT_DIR.parent),
                    help="hive 系统仓根目录（默认脚本所在仓）")
    ap.add_argument("--branch", default=DEFAULT_BRANCH,
                    help=f"孤儿分支名（默认 {DEFAULT_BRANCH}）")
    ap.add_argument("--out-worktree", default=None,
                    help="把孤儿分支检出保留到指定目录（必须不存在或为空）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只构建/校验并打印摘要，不更新 ref")
    ap.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = ap.parse_args(argv)
    try:
        res = publish_seed_branch(
            Path(args.repo), branch=args.branch,
            out_worktree=Path(args.out_worktree) if args.out_worktree else None,
            dry_run=args.dry_run)
    except PublishError as exc:
        res = {"ok": False, "repo": str(Path(args.repo).resolve()),
               "branch": args.branch, "dry_run": bool(args.dry_run),
               "error": str(exc)}
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res.get("ok"):
            state = ("dry-run" if res["dry_run"] else
                     ("未变化（幂等）" if not res["changed"] else "已更新本地 ref"))
            print(f"seed 分支发布成功: {res['branch']} @ {res['commit'][:12]} "
                  f"(files={res['files']}, orphan={res['orphan']}, {state})")
            if res.get("out_worktree"):
                print(f"检出目录: {res['out_worktree']}")
            if not res["dry_run"]:
                for h in res.get("hints") or []:
                    print(f"下一步: {h}")
            elif res.get("would_change"):
                print(f"dry-run: 将更新 refs/heads/{res['branch']} → {res['commit'][:12]}")
        else:
            print(f"seed 分支发布失败: {res.get('error', '未知错误')}")
            for it in res.get("issues") or []:
                print(f"  [{it.get('code')}] {it.get('path')}: {it.get('detail')}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多远端 main 对齐：hive remotes status/sync（T-1649）。

读取一个 git 仓库的 remote 列表，比较本地 ``main`` 与各远端 ``main`` 的
commit 与祖先关系，输出 schema ``hive.remotes/v1``：

    {"schema": "hive.remotes/v1", "ok": bool, "repo": "<path>",
     "repo_name": "...", "local": {"branch": "main", "sha": "..."},
     "remotes": [{"name", "ref", "sha", "behind", "ahead", "syncable",
                  "state", "error"}],
     "hints": ["..."], "dry_run": bool, "applied": [...]}

口径：
* ``ahead``  = 本地独有提交数（本地领先远端）
* ``behind`` = 远端独有提交数（本地落后远端）
* ``syncable`` = 远端落后本地且本地可快进（远端 main 是本地 main 祖先）
* 默认 dry-run，只读（不改任何远端）；``sync --apply`` 仅对 ``syncable`` 远端
  执行 ``git push <remote> <local_sha>:refs/heads/main``；绝不 force，分叉/本地
  落后一律跳过并给出 hints。
纯标准库，跨平台。
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SCHEMA = "hive.remotes/v1"
BRANCH = "main"


class RemotesError(Exception):
    pass


def _git_timeout() -> float:
    raw = os.environ.get("HIVE_NET_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return 60.0


def _redact(text) -> str:
    out = str(text or "")
    out = re.sub(r"(?i)(bearer\s+)\S+", r"\1***", out)
    out = re.sub(r"(://)[^/@\s]+@", r"\1***@", out)
    return out.strip()


def _git(repo: Path, *args, timeout: float = 60.0, check: bool = False):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git"] + list(args), cwd=str(repo), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=["git"] + list(args), returncode=124, stdout="",
            stderr=f"timeout after {timeout:g}s")
    except OSError as exc:
        return subprocess.CompletedProcess(
            args=["git"] + list(args), returncode=127, stdout="", stderr=str(exc))


def _err_tail(proc, lines: int = 6) -> str:
    text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    rows = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return _redact("\n".join(rows[-lines:]))


def _is_git_repo(repo: Path) -> bool:
    return (repo / ".git").exists()


def _remote_names(repo: Path) -> list:
    proc = _git(repo, "remote")
    if proc.returncode != 0:
        raise RemotesError(f"读取 remote 失败：{_err_tail(proc)}")
    names = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    head = [n for n in ("origin", "gitcode", "github") if n in names]
    return head + sorted(n for n in names if n not in head)


def _local_main_sha(repo: Path) -> str:
    proc = _git(repo, "rev-parse", "--verify", f"refs/heads/{BRANCH}^{{commit}}")
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _remote_main_sha(repo: Path, remote: str, timeout: float):
    proc = _git(repo, "ls-remote", "--refs", remote, f"refs/heads/{BRANCH}",
                timeout=timeout)
    if proc.returncode != 0:
        return "", _err_tail(proc)
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == f"refs/heads/{BRANCH}":
            return parts[0].strip(), ""
    return "", ""


def _ensure_object(repo: Path, sha: str, remote: str, timeout: float):
    proc = _git(repo, "cat-file", "-e", sha + "^{commit}")
    if proc.returncode == 0:
        return ""
    proc = _git(repo, "fetch", "-q", "--no-tags", remote,
                f"refs/heads/{BRANCH}", timeout=timeout)
    if proc.returncode != 0:
        return _err_tail(proc) or "fetch 远端 main 失败"
    proc = _git(repo, "cat-file", "-e", sha + "^{commit}")
    if proc.returncode != 0:
        return "远端提交对象在本地不可用"
    return ""


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    proc = _git(repo, "merge-base", "--is-ancestor", older, newer)
    return proc.returncode == 0


def _compare_counts(repo: Path, local_sha: str, remote_sha: str):
    proc = _git(repo, "rev-list", "--left-right", "--count",
                f"{local_sha}...{remote_sha}")
    if proc.returncode != 0:
        return None, _err_tail(proc)
    try:
        left, right = (proc.stdout or "").strip().split()[:2]
        return (int(left), int(right)), ""
    except (ValueError, IndexError):
        return None, "无法解析 rev-list 计数"


def _compare_remote(repo: Path, name: str, local_sha: str, timeout: float) -> dict:
    entry = {"name": name, "ref": f"refs/heads/{BRANCH}", "sha": "",
             "behind": 0, "ahead": 0, "syncable": False,
             "state": "error", "error": ""}
    remote_sha, err = _remote_main_sha(repo, name, timeout)
    if err:
        entry["error"] = err
        return entry
    if not remote_sha:
        entry["state"] = "missing"
        return entry
    entry["sha"] = remote_sha
    if remote_sha == local_sha:
        entry["state"] = "aligned"
        return entry
    err = _ensure_object(repo, remote_sha, name, timeout)
    if err:
        entry["error"] = err
        return entry
    counts, err = _compare_counts(repo, local_sha, remote_sha)
    if counts is None:
        entry["error"] = err
        return entry
    ahead, behind = counts
    entry["ahead"] = ahead
    entry["behind"] = behind
    if behind == 0 and ahead > 0 and _is_ancestor(repo, remote_sha, local_sha):
        entry["state"] = "ahead"  # 远端落后本地，可快进推送
        entry["syncable"] = True
    elif behind > 0 and ahead == 0:
        entry["state"] = "behind"  # 本地落后远端，需本地先快进拉取
    elif behind > 0 and ahead > 0:
        entry["state"] = "diverged"
    else:
        entry["state"] = "diverged" if (ahead or behind) else "aligned"
    return entry


def _hints_for(entry: dict) -> str:
    name = entry.get("name")
    state = entry.get("state")
    if state == "error":
        return f"`{name}` 远端读取失败：{entry.get('error') or '未知错误'}"
    if state == "missing":
        return f"`{name}` 远端没有 main 分支，已跳过（不自动创建）"
    if state == "aligned":
        return f"`{name}` 已与本地 main 对齐"
    if state == "ahead":
        return (f"`{name}` 落后本地 {entry.get('ahead')} 个提交，可安全快进："
                "`hive.py remotes sync --apply`")
    if state == "behind":
        return (f"`{name}` 领先本地 {entry.get('behind')} 个提交，本地需先拉取快进"
                "（拒绝 force push）")
    if state == "diverged":
        return (f"`{name}` 与本地 main 已分叉（本地领先 {entry.get('ahead')} / "
                f"落后 {entry.get('behind')}），拒绝 force 推送，请人工处理")
    return f"`{name}` 状态 {state}"


def status(repo, repo_name: str = "") -> dict:
    """只读比较本地 main 与各远端 main，返回 hive.remotes/v1。"""
    path = Path(repo).expanduser().resolve()
    if not _is_git_repo(path):
        raise RemotesError(f"不是 git 仓库：{path}")
    local_sha = _local_main_sha(path)
    if not local_sha:
        raise RemotesError(f"本地没有 {BRANCH} 分支，无法对比远端 main")
    timeout = _git_timeout()
    entries = []
    for name in _remote_names(path):
        entries.append(_compare_remote(path, name, local_sha, timeout))
    hints = [_hints_for(e) for e in entries]
    if not entries:
        hints.append("未配置任何 git remote")
    has_error = any(e.get("state") == "error" for e in entries)
    return {
        "schema": SCHEMA,
        "ok": not has_error,
        "repo": str(path),
        "repo_name": str(repo_name or path.name),
        "local": {"branch": BRANCH, "sha": local_sha},
        "remotes": entries,
        "hints": hints,
        "dry_run": True,
        "applied": [],
    }


def sync(repo, repo_name: str = "", apply: bool = False) -> dict:
    """对齐远端 main：默认 dry-run；apply=True 仅快进推送 syncable 远端。"""
    before = status(repo, repo_name=repo_name)
    if not apply:
        before["dry_run"] = True
        return before
    path = Path(repo).expanduser().resolve()
    local_sha = before["local"]["sha"]
    applied = []
    push_failed = False
    for entry in before["remotes"]:
        if not entry.get("syncable") or entry.get("state") != "ahead":
            continue
        name = entry["name"]
        proc = _git(path, "push", name,
                    f"{local_sha}:refs/heads/{BRANCH}", timeout=_git_timeout())
        ok = proc.returncode == 0
        after_sha, _err = _remote_main_sha(path, name, _git_timeout())
        action = {"remote": name, "action": "push", "ok": ok,
                  "before": entry.get("sha") or "", "after": after_sha}
        if not ok:
            push_failed = True
            action["error"] = _err_tail(proc) or "git push 失败"
        applied.append(action)
    res = status(path, repo_name=repo_name)
    res["dry_run"] = False
    res["applied"] = applied
    if push_failed:
        res["ok"] = False
        res["hints"].append("存在推送失败的远端，详见 applied[].error")
    return res


def summary_text(res: dict) -> str:
    local_sha = (res.get("local") or {}).get("sha") or ""
    lines = [f"remotes: repo={res.get('repo')} local=main@{(local_sha or '')[:12]}"]
    for e in res.get("remotes") or []:
        lines.append(
            f"- {e.get('name')}: {e.get('state')} sha={(e.get('sha') or '')[:12] or '-'} "
            f"ahead={e.get('ahead')} behind={e.get('behind')} "
            f"syncable={str(bool(e.get('syncable'))).lower()}"
            + (f" error={e.get('error')}" if e.get("error") else ""))
    for a in res.get("applied") or []:
        lines.append(
            f"applied: {a.get('remote')} {a.get('action')} ok={str(bool(a.get('ok'))).lower()} "
            f"{(a.get('before') or '')[:12]} -> {(a.get('after') or '')[:12]}")
    for h in res.get("hints") or []:
        lines.append(f"hint: {h}")
    return "\n".join(lines)

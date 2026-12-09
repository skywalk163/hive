"""T-0739：`status` 默认路径的三个热点回归。

现场（2026-12-09，fb98，590 张卡，`status --profile --json`）::

    [profile] cards+sync=17208ms rows=3976ms render=204ms total=21387ms

拆开看三笔纯浪费：

1. `_status_autosync` 在一次 status 里把 `assess_sync_state()` 跑了 3–4 遍
   （同步前判定 / fetch 后复算 / merge 后复算 / **窗口未到分支又复算一次**），
   每遍 5 个 git 子进程；同一份 `git status --porcelain` 一次 status 出现两次
   （3.99s + 3.17s）。
2. `prime_ref_cache(kinds=("res",))` 对 590 张卡盲拼 `origin/res/<tid>:...`，
   实际只有 72 个 `refs/remotes/origin/res/*`，590 次不存在 ref 的解析
   （本机 600 缺失 ref 实测 2.18s，含内容 6.99s）。
3. `assess_sync_state` 内部 4 个 rev/ancestor 子进程可以压成 1–2 个。

本文件钉住修复后的口径：
- 600 卡一次 `status --json` 的 git 子进程数 ≤ 6（改造前 13）；
- `git status --porcelain` 每次 status 只跑 1 次；
- `res` 批量只探实际存续的 ref（缺失的记 None，零子进程）；
- 输出字段与改造前 fixture **逐字段一致**（`tests/fixtures/status_perf_rows.json`
  是改代码前用原始实现生成的，不含易变字段 `sync_health`）。

为了不依赖网络/裸仓：夹具仓库自己 `update-ref refs/remotes/origin/main`，
并用 `HIVE_SYNC_NO_AUTOSYNC=1` 关掉自动同步（稳态看板就是「窗口未到」这条路径）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import hive
import hive_repos

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "status_perf_rows.json"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_TERMINAL_PROMPT": "0",
}

CARD = """---
id: {tid}
title: {title}
state: {state}
repo: hive
priority: P2
---
性能夹具正文
"""

SYNC_ENV_KEYS = (
    hive_repos.SYNC_ENV_TIER, hive_repos.SYNC_ENV_HEAD_SHA,
    hive_repos.SYNC_ENV_EVENT, hive_repos.SYNC_ENV_FORCE,
    hive_repos.SYNC_ENV_STATE, hive_repos.SYNC_ENV_DISABLE,
    hive.FETCH_ALWAYS_ENV,
)


# --------------------------------------------------------------------------- #
# 夹具仓库：不联网、不起裸仓，一条 update-ref 造 origin/main
# --------------------------------------------------------------------------- #

def git_run(args, cwd, check=True, input=None):
    # stdin 必须走字节：text=True 会把 \n 翻成 \r\n，mktree 的 entry 名会带 \r
    # （Windows 上实测把 claims/T-9102.json 写成 "claims\r/T-9102.json\r"）。
    if input is None:
        p = subprocess.run(["git", *args], cwd=str(cwd), text=True,
                           capture_output=True, env={**os.environ, **GIT_ENV})
    else:
        raw = subprocess.run(["git", *args], cwd=str(cwd),
                             input=input.encode("utf-8"), capture_output=True,
                             env={**os.environ, **GIT_ENV})
        p = subprocess.CompletedProcess(
            raw.args, raw.returncode,
            (raw.stdout or b"").decode("utf-8", "replace"),
            (raw.stderr or b"").decode("utf-8", "replace"))
    if check and p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} 失败: {p.stderr[-800:]}")
    return p


def init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git_run(["init", "-q", "-b", "main"], root)
    return root


def write_card(root: Path, tid: str, state: str = "ready",
               title: str = "") -> None:
    (root / "tasks").mkdir(exist_ok=True)
    (root / "tasks" / f"{tid}.md").write_text(
        CARD.format(tid=tid, title=title or f"卡 {tid}", state=state),
        encoding="utf-8")


def commit_all(root: Path, msg: str = "cards") -> None:
    git_run(["add", "-A"], root)
    git_run(["commit", "-q", "-m", msg], root)


def set_origin_main(root: Path) -> None:
    git_run(["update-ref", "refs/remotes/origin/main", "HEAD"], root)


def make_ref_commit(root: Path, ref: str, path: str, payload: dict) -> None:
    """在 HEAD 之上造一个只含 ``path`` 的提交，并挂到 ``refs/remotes/<ref>``。"""
    blob = git_run(["hash-object", "-w", "--stdin"], root,
                   input=json.dumps(payload, ensure_ascii=False)).stdout.strip()
    parts = path.split("/")
    tree = git_run(["mktree"], root,
                   input=f"100644 blob {blob}\t{parts[-1]}\n").stdout.strip()
    for name in reversed(parts[:-1]):     # mktree 不接受带斜杠的路径，逐层包
        tree = git_run(["mktree"], root,
                       input=f"040000 tree {tree}\t{name}\n").stdout.strip()
    commit = git_run(["commit-tree", tree, "-p", "HEAD", "-m", ref],
                     root).stdout.strip()
    git_run(["update-ref", f"refs/remotes/{ref}", commit], root)


def build_repo(root: Path, n_cards: int, res_tids: tuple[str, ...] = ()) -> Path:
    """造一个 ``n_cards`` 张卡的协调仓；只有 ``res_tids`` 真有 res 分支。"""
    init_repo(root)
    for i in range(1, n_cards + 1):
        write_card(root, f"T-{9000 + i:04d}")
    commit_all(root)
    set_origin_main(root)
    for tid in res_tids:
        make_ref_commit(root, f"origin/res/{tid}", f"results/{tid}.json",
                        {"status": "failed", "summary": "# 失败",
                         "agent": "t", "fence": 1})
    return root


FIXTURE_CARDS = (
    ("T-9101", "ready"),
    ("T-9102", "assigned"),
    ("T-9103", "blocked"),
    ("T-9104", "done"),
    ("T-9105", "ready"),
    ("T-9106", "ready"),
)


def build_fixture_repo(root: Path) -> Path:
    init_repo(root)
    for tid, state in FIXTURE_CARDS:
        write_card(root, tid, state)
    commit_all(root)
    set_origin_main(root)
    # 领取中的卡：卡面 assigned + claim 分支 → 显示 running
    make_ref_commit(root, "origin/claim/T-9102", "claims/T-9102.json", {
        "agent": "doubao-win", "claimed_at": "2026-12-09T10:00:00+08:00",
        "lease_until": "2099-01-01T00:00:00+08:00", "lease_id": "l1",
        "fence": 1,
    })
    # 进度推送：卡面 ready 不变，只多一个 status 分支
    make_ref_commit(root, "origin/status/T-9105", "status/T-9105.json", {
        "state": "running", "progress": 30,
        "updated_at": "2026-12-09T10:01:00+08:00",
    })
    # 失败结果：显示态 failed
    make_ref_commit(root, "origin/res/T-9106", "results/T-9106.json", {
        "status": "failed", "summary": "# 失败", "agent": "doubao-win",
        "fence": 1,
    })
    return root


def run_status(repo: Path) -> list:
    h = hive.Hive(repo)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        h.cmd_status(as_json=True)
    return json.loads(buf.getvalue())


def _strip_volatile(rows: list) -> list:
    """去掉每次都会变的 sync_health（时间戳/节流窗口/绝对路径）。"""
    return [{k: v for k, v in row.items() if k != "sync_health"} for row in rows]


def write_fixture(path: Path) -> None:
    import tempfile
    os.environ[hive_repos.SYNC_ENV_DISABLE] = "1"   # 不联网、不 fetch
    os.environ["HIVE_CLAIM_BACKEND"] = "git"
    with tempfile.TemporaryDirectory() as td:
        repo = build_fixture_repo(Path(td) / "hive-fixture")
        rows = run_status(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_strip_volatile(rows), ensure_ascii=False, indent=2,
                   sort_keys=True) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# 子进程计数
# --------------------------------------------------------------------------- #

@pytest.fixture()
def clean_sync_env(monkeypatch, tmp_path):
    hive._ls_remote_cache.clear()
    for key in SYNC_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(hive_repos.SYNC_ENV_STATE,
                       str(tmp_path / "sync-state.json"))
    monkeypatch.setenv(hive_repos.SYNC_ENV_DISABLE, "1")
    monkeypatch.setenv("HIVE_CLAIM_BACKEND", "git")
    yield
    hive._ls_remote_cache.clear()


class GitCounter:
    """数「真正 spawn 出去的 git 进程」，不管走 hive.run 还是 hive_repos。"""

    def __init__(self):
        self.calls: list[list[str]] = []
        self._real = subprocess.run

    def __call__(self, cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd:
            argv = [str(x) for x in cmd]
            if Path(argv[0]).name.lower() in ("git", "git.exe"):
                self.calls.append(argv)
        return self._real(cmd, *a, **kw)

    def count(self, *prefix) -> int:
        return sum(1 for argv in self.calls if tuple(argv[1:1 + len(prefix)]) == prefix)


@pytest.fixture()
def git_counter(monkeypatch):
    counter = GitCounter()
    # hive.py 的 _CaptureToFileProxy 与 hive_repos 用的是同一个 subprocess 模块，
    # 在模块属性上装钩子即可覆盖两条出口。
    monkeypatch.setattr(subprocess, "run", counter)
    return counter


# --------------------------------------------------------------------------- #
# 1. 600 卡：一次 status 的 git 子进程 ≤ 6，porcelain 只跑 1 次
# --------------------------------------------------------------------------- #

def test_status_600_cards_git_subprocess_budget(tmp_path, clean_sync_env,
                                                git_counter):
    repo = build_repo(tmp_path / "hive600", n_cards=600,
                      res_tids=("T-9001", "T-9002", "T-9003"))
    git_counter.calls.clear()          # 只数 status 本身，不数造夹具
    rows = run_status(repo)
    assert len(rows) == 600

    total = len(git_counter.calls)
    assert total <= 6, f"git 子进程 {total} 次 > 6：{git_counter.calls}"
    assert git_counter.count("status", "--porcelain") == 1, \
        f"porcelain 重复：{git_counter.calls}"


def test_status_200_cards_keeps_budget(tmp_path, clean_sync_env, git_counter):
    repo = build_repo(tmp_path / "hive200", n_cards=200,
                      res_tids=("T-9001",))
    git_counter.calls.clear()
    assert len(run_status(repo)) == 200
    assert len(git_counter.calls) <= 6, git_counter.calls


# --------------------------------------------------------------------------- #
# 2. res 批量只探存续 ref；缺失的记 None（读的时候零子进程）
# --------------------------------------------------------------------------- #

def test_prime_ref_cache_only_probes_existing_res_refs(tmp_path, clean_sync_env,
                                                       monkeypatch):
    repo = init_repo(tmp_path / "hive-res")
    for i in range(1, 41):
        write_card(repo, f"T-{9200 + i:04d}")
    commit_all(repo)
    set_origin_main(repo)
    make_ref_commit(repo, "origin/res/T-9201", "results/T-9201.json",
                    {"status": "failed"})
    make_ref_commit(repo, "origin/res/T-9202", "results/T-9202.json",
                    {"status": "failed"})

    seen: dict = {}

    def fake_batch(root, specs):
        seen["specs"] = list(specs)
        return {spec: None for spec in specs}

    monkeypatch.setattr(hive, "read_ref_files_batch", fake_batch)
    h = hive.Hive(repo)
    assert h.prime_ref_cache(h.cards()) is True

    res_specs = [s for s in seen["specs"] if s.startswith("origin/res/")]
    assert res_specs == [
        "origin/res/T-9201:results/T-9201.json",
        "origin/res/T-9202:results/T-9202.json",
    ], res_specs

    cache = h._ref_cache
    missing = "origin/res/T-9240:results/T-9240.json"
    assert missing in cache and cache[missing] is None, "缺失 ref 必须缓存 None"


def test_result_info_missing_res_uses_cache_without_git(tmp_path, clean_sync_env,
                                                        monkeypatch):
    repo = build_repo(tmp_path / "hive-miss", n_cards=3)
    h = hive.Hive(repo)
    h.cards()                      # 预热：res 全缺失 → 缓存 None
    calls: list = []
    monkeypatch.setattr(hive, "read_ref_file",
                        lambda *a, **k: calls.append(a) or None)
    assert h.result_info("T-9002") is None
    assert calls == [], f"缺失 res 不该再逐卡起 git：{calls}"


# --------------------------------------------------------------------------- #
# 3. 输出与改造前 fixture 逐字段一致
# --------------------------------------------------------------------------- #

def test_status_rows_match_pre_change_fixture(tmp_path, clean_sync_env):
    if not FIXTURE.exists():
        pytest.fail(f"缺少改造前 fixture：{FIXTURE}（用 write_fixture() 生成）")
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rows = _strip_volatile(run_status(build_fixture_repo(tmp_path / "hive-fix")))
    assert rows == expected


# --------------------------------------------------------------------------- #
# 4. 三态判定本身的子进程数（3 条：porcelain + show-ref + rev-list）
# --------------------------------------------------------------------------- #

def test_assess_sync_state_uses_three_git_calls(tmp_path, clean_sync_env,
                                                monkeypatch):
    repo = build_repo(tmp_path / "hive-assess", n_cards=2)
    seen: list[list[str]] = []
    real = hive_repos._git_live

    def spy(args, cwd, timeout=10.0):
        seen.append(list(args))
        return real(args, cwd, timeout=timeout)

    monkeypatch.setattr(hive_repos, "_git_live", spy)
    state = hive_repos.assess_sync_state(repo)
    assert state["state"] == hive_repos.UP_TO_DATE
    assert [a[0] for a in seen] == ["status", "show-ref", "rev-list"], seen


def test_assess_sync_state_behind_and_diverged_semantics(tmp_path,
                                                         clean_sync_env):
    repo = build_repo(tmp_path / "hive-behind", n_cards=1)
    # 远端在 HEAD 之上多一个提交 → behind + ff_possible
    (repo / "remote.txt").write_text("r\n", encoding="utf-8")
    git_run(["add", "-A"], repo)
    git_run(["commit", "-q", "-m", "remote ahead"], repo)
    remote_sha = git_run(["rev-parse", "HEAD"], repo).stdout.strip()
    git_run(["update-ref", "refs/remotes/origin/main", remote_sha], repo)
    git_run(["reset", "-q", "--hard", "HEAD~1"], repo)
    state = hive_repos.assess_sync_state(repo)
    assert state["behind"] is True and state["ff_possible"] is True
    assert state["diverged"] is False
    assert state["state"] == hive_repos.CLEAN_FF


if __name__ == "__main__":  # pragma: no cover - 生成 fixture 的入口
    write_fixture(FIXTURE)
    print(f"wrote {FIXTURE}")

"""T-0737 回归：`tools/git_hygiene.py` 只预演、可回滚地清掉孤儿 `.idx`。

现场：协调仓 `git count-objects -vH` 报 11 条 `no corresponding .pack`
（中断的 gc 留下的 `.idx`，没有同名 `.pack`）。这类残骸会让部分 git 命令
变慢/报错，也让 `git fsck` 的输出被噪音淹没。

口径：默认只列不动；`--apply` 移到 `.git/orphan-idx-backup-<ts>/`，
给出回滚命令，绝不删 `.pack`、不动 refs/工作区。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import git_hygiene  # noqa: E402


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    return tmp_path


def _pack(repo: Path) -> Path:
    p = repo / ".git" / "objects" / "pack"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _orphan(repo: Path, name: str = "pack-deadbeef") -> Path:
    idx = _pack(repo) / f"{name}.idx"
    idx.write_bytes(b"PACKIDX-orphan")
    return idx


def test_orphan_idxs_ignores_idx_with_pack(repo):
    idx = _orphan(repo, "pack-good")
    idx.with_suffix(".pack").write_bytes(b"PACK")
    assert git_hygiene.orphan_idxs(_pack(repo)) == []


def test_dry_run_lists_but_keeps_files(repo, capsys):
    idx = _orphan(repo)
    code = git_hygiene.main(["--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == git_hygiene.EXIT_FOUND, out
    assert idx.name in out, out
    assert idx.exists(), "预演不许动文件"
    assert not list((repo / ".git").glob("orphan-idx-backup-*"))


def test_apply_moves_to_backup_and_rollback_is_documented(repo, capsys):
    idx = _orphan(repo)
    code = git_hygiene.main(["--repo", str(repo), "--apply"])
    out = capsys.readouterr().out
    assert code == git_hygiene.EXIT_OK, out
    assert not idx.exists(), "apply 后孤儿 idx 应该已经不在原位"
    backups = list((repo / ".git").glob("orphan-idx-backup-*"))
    assert len(backups) == 1, backups
    moved = backups[0] / idx.name
    assert moved.exists() and moved.read_bytes() == b"PACKIDX-orphan"
    assert "回滚命令" in out, out

    # 再跑一次：已经干净
    again = git_hygiene.main(["--repo", str(repo)])
    assert again == git_hygiene.EXIT_OK
    assert "干净" in capsys.readouterr().out


def test_pack_files_are_never_touched(repo):
    idx = _orphan(repo, "pack-alive")
    pack = idx.with_suffix(".pack")
    pack.write_bytes(b"PACK")
    orphan = _orphan(repo, "pack-dead")
    git_hygiene.main(["--repo", str(repo), "--apply"])
    assert pack.exists() and pack.read_bytes() == b"PACK"
    assert not orphan.exists()


def test_not_a_repo_is_usage_error(tmp_path, capsys):
    code = git_hygiene.main(["--repo", str(tmp_path)])
    assert code == git_hygiene.EXIT_USAGE
    assert "不是 git 仓库" in capsys.readouterr().err

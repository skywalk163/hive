#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作区身份与体检：hive workspace status / .hive/workspace.json（T-1609）。

schema ``hive.workspace/v1``：
* kind：``seed``（init --fresh 写 marker）/ ``live``（有运行数据或 marker 标 live）/
  ``unknown``（空目录、无 marker、无运行数据）；
* counts：各运行数据目录里「非模板」文件数（模板 ``*_template.md`` 与 ``.gitkeep`` 不算）；
* clean：没有任何 live 运行数据；
* hints：给人看的一句话建议。

只读本机目录，不 fetch、不写文件（写 marker 只通过 write_marker 显式调用）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "hive.workspace/v1"
MARKER_REL = Path(".hive") / "workspace.json"

# 与 hive_init.LIVE_DATA_DIRS 保持一致（两边不能互相 import，避免脚本/模块耦合）
DATA_DIRS = (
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

VALID_KINDS = ("seed", "live", "unknown")


def is_template_file(name: str) -> bool:
    return name == ".gitkeep" or name == "_template.md" or name.endswith("_template.md")


def read_marker(root) -> dict | None:
    p = Path(root) / MARKER_REL
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_marker(root, kind: str = "seed", version: str = "") -> dict:
    """写 .hive/workspace.json（保留已有 created_at，更新 updated_at）。"""
    if kind not in VALID_KINDS:
        raise ValueError(f"非法 kind: {kind}")
    root = Path(root).resolve()
    p = root / MARKER_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    old = read_marker(root) or {}
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    data = {
        "schema": SCHEMA,
        "kind": kind,
        "created_at": old.get("created_at") or now,
        "version": version or old.get("version") or "",
    }
    if old:
        data["updated_at"] = now
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def count_live(root) -> dict[str, int]:
    """各运行数据目录中非模板文件的数量（递归，不跟随符号链接）。"""
    root = Path(root)
    counts: dict[str, int] = {}
    for dname in DATA_DIRS:
        d = root / dname
        n = 0
        if d.is_dir():
            for dirpath, dirnames, filenames in os.walk(d, followlinks=False):
                dirnames[:] = [x for x in dirnames if x != ".git"]
                for fn in filenames:
                    if not is_template_file(fn):
                        n += 1
        counts[dname] = n
    return counts


def detect(root) -> dict:
    """返回 hive.workspace/v1 状态字典。"""
    root = Path(root).resolve()
    counts = count_live(root)
    total_live = sum(counts.values())
    marker = read_marker(root)
    marker_kind = str((marker or {}).get("kind") or "").strip().lower()

    if marker_kind in ("seed", "live"):
        kind = marker_kind
    elif total_live > 0:
        # 已有 tasks/results 等运行数据且无 marker → 推断为维护者 live 工作区
        kind = "live"
    else:
        kind = "unknown"

    clean = total_live == 0
    hints: list[str] = []
    if kind == "seed":
        if clean:
            hints.append("干净 seed 工作区（kind=seed）：可直接使用；"
                         "升级系统代码用 scripts/upgrade_from_seed.py")
        else:
            hints.append(f"marker 标为 seed 但发现 {total_live} 个运行数据文件："
                         "可执行 hive init --fresh --force 重新清理")
    elif kind == "live":
        if marker_kind == "live":
            hints.append(f"live 工作区（marker kind=live，运行数据 {total_live} 个）")
        else:
            hints.append(f"未发现 .hive/workspace.json，但存在 {total_live} 个运行数据文件"
                         "（tasks/results 等）→ 推断为维护者/旧 live 工作区")
        hints.append("新用户取得干净系统：git clone 后 hive init --fresh --force，"
                     "或直接 clone seed 分支")
    else:
        hints.append("空工作区（无 marker、无运行数据）：执行 python3 hive.py init 初始化，"
                     "或 python3 hive.py init --fresh 生成干净 seed 工作区")

    return {
        "schema": SCHEMA,
        "kind": kind,
        "clean": clean,
        "total_live": total_live,
        "counts": counts,
        "marker": marker,
        "hints": hints,
        "root": str(root),
    }


def summary_line(status: dict) -> str:
    """doctor 末尾的单行摘要（不影响 doctor 退出判定）。"""
    counts = status.get("counts") or {}
    parts = " ".join(f"{k}={counts.get(k, 0)}" for k in DATA_DIRS)
    hint = (status.get("hints") or [""])[0]
    return (f"[Workspace] kind={status.get('kind')} clean={str(bool(status.get('clean'))).lower()} "
            f"live={status.get('total_live')} ({parts})"
            + (f" — {hint}" if hint else ""))


def report_text(status: dict) -> str:
    counts = status.get("counts") or {}
    lines = [
        f"workspace: {status.get('root')}",
        f"schema: {status.get('schema')}",
        f"kind: {status.get('kind')}",
        f"clean: {str(bool(status.get('clean'))).lower()}",
        f"total_live: {status.get('total_live')}",
        "counts: " + " ".join(f"{k}={counts.get(k, 0)}" for k in DATA_DIRS),
    ]
    marker = status.get("marker")
    if marker:
        lines.append(f"marker: kind={marker.get('kind')} version={marker.get('version', '')} "
                     f"created_at={marker.get('created_at', '')}")
    else:
        lines.append("marker: (none)")
    hints = status.get("hints") or []
    if hints:
        lines.append("hints:")
        lines.extend(f"  - {h}" for h in hints)
    return "\n".join(lines)

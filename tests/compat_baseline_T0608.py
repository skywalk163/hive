#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0608 旧卡兼容比对：升级前后 `hive task list --json` 快照逐字段比对。

用法（在 hive 仓根目录）::

    python3 tests/compat_baseline_T0608.py --before before.json --after after.json

判定口径（与任务书一致）：

- 卡片数量、顺序（按 id 数值升序）、id 序列必须完全一致；
- 升级前已有的字段，值必须完全一致（按 JSON 深比较，类型也算数）；
- 只允许新增 ``ALLOWED_NEW_FIELDS`` 里的字段，出现别的键即失败；
- 通过时打印一句结论：``N 张卡，仅新增字段 M 个（a、b），无值变更``。

退出码：0 = 通过；1 = 有差异；2 = 输入文件坏掉。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# T-0600~T-0607 新增的、允许出现在升级后快照里的字段。
# project / series / series_role 只在非默认值/有系列时才出现。
ALLOWED_NEW_FIELDS = (
    "machine",
    "machine_text",
    "machine_ok",
    "machine_reasons",
    "project",
    "series",
    "series_role",
)

_TID_RE = re.compile(r"^T-(\d+)$")


class SnapshotError(ValueError):
    """快照不是 `task list --json` 的形状。"""


def load_snapshot(path) -> list:
    """读一份快照；接受顶层数组，也接受 ``{"tasks": [...]}``（--board 形态）。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict):
        raw = raw.get("tasks")
    if not isinstance(raw, list):
        raise SnapshotError(f"{path} 不是任务数组（拿到 {type(raw).__name__}）")
    for row in raw:
        if not isinstance(row, dict) or not str(row.get("id") or "").strip():
            raise SnapshotError(f"{path} 里有行缺少 id：{row!r}")
    return raw


def _tid_key(tid: str) -> tuple:
    m = _TID_RE.match(str(tid))
    return (0, int(m.group(1)), str(tid)) if m else (1, 0, str(tid))


def _same(a, b) -> bool:
    """JSON 深比较：排序键后序列化，数字/字符串/布尔类型都参与比较。"""
    return json.dumps(a, ensure_ascii=False, sort_keys=True) == \
        json.dumps(b, ensure_ascii=False, sort_keys=True)


def compare(before: list, after: list) -> dict:
    """比对两份快照，返回报告 dict（不打印、不退出，方便测试直接调）。"""
    errors: list[str] = []
    warnings: list[str] = []
    new_fields: set[str] = set()

    if len(before) != len(after):
        errors.append(f"卡片数量变了：升级前 {len(before)} 张，升级后 {len(after)} 张")

    before_ids = [str(row.get("id")) for row in before]
    after_ids = [str(row.get("id")) for row in after]
    if before_ids != after_ids:
        missing = [t for t in before_ids if t not in set(after_ids)]
        added = [t for t in after_ids if t not in set(before_ids)]
        if missing:
            errors.append("升级后少了这些卡：" + "、".join(missing[:10]))
        if added:
            errors.append("升级后多了这些卡：" + "、".join(added[:10]))
        if not missing and not added:
            errors.append("卡片顺序变了（id 序列不一致）")

    for ids, label in ((before_ids, "升级前"), (after_ids, "升级后")):
        if ids != sorted(ids, key=_tid_key):
            errors.append(f"{label}快照不是按 id 升序：{ids[:5]}…")

    for old, new in zip(before, after):
        tid = str(old.get("id"))
        if tid != str(new.get("id")):
            continue                      # 顺序问题已在上面报过，不重复刷屏
        for key, old_value in old.items():
            if key not in new:
                errors.append(f"{tid} 丢了字段 {key}")
                continue
            if not _same(old_value, new[key]):
                errors.append(
                    f"{tid} 字段 {key} 值变了：{old_value!r} → {new[key]!r}")
        for key in new:
            if key not in old:
                new_fields.add(key)
                if key not in ALLOWED_NEW_FIELDS:
                    errors.append(f"{tid} 出现了未登记的新字段 {key}")

    if new_fields and not (new_fields <= set(ALLOWED_NEW_FIELDS)):
        warnings.append("新增字段超出白名单：" + "、".join(sorted(new_fields)))

    if errors:
        summary = f"{len(before)} 张卡，比对发现 {len(errors)} 处差异（见下）"
    else:
        names = "、".join(sorted(new_fields)) or "无"
        summary = (f"{len(before)} 张卡，仅新增字段 {len(new_fields)} 个"
                   f"（{names}），无值变更")
    return {
        "ok": not errors,
        "cards": len(before),
        "new_fields": sorted(new_fields),
        "errors": errors,
        "warnings": warnings,
        "summary": summary,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="比对升级前后的 hive task list --json 快照（T-0608）")
    parser.add_argument("--before", required=True, help="升级前导出的 JSON")
    parser.add_argument("--after", required=True, help="升级后导出的 JSON")
    parser.add_argument("--quiet", action="store_true", help="只打印结论与错误")
    args = parser.parse_args(argv)

    try:
        before = load_snapshot(args.before)
        after = load_snapshot(args.after)
    except (OSError, ValueError) as exc:
        print(f"快照读取失败：{exc}", file=sys.stderr)
        return 2

    report = compare(before, after)
    if not args.quiet:
        print(f"升级前：{args.before}（{len(before)} 张卡）")
        print(f"升级后：{args.after}（{len(after)} 张卡）")
    for line in report["errors"]:
        print(f"  ✗ {line}")
    for line in report["warnings"]:
        print(f"  ! {line}")
    print(report["summary"])
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

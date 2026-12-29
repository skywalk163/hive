#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨组 FDE 演示总览生成/校验（T-1525，fde.demo.overview/v1）。

扫描各 FDE 组（fde-vNN）done 卡的 demo_ref 与目标文档，生成
docs/FDE演示总览.md（按组分节：演示/验收文档链接、覆盖卡数、缺失清单）。
``--check`` 校验总览与当前仓一致且被引用文件/锚点存在，不一致 exit 1。

用法：
    python scripts/fde_demo_overview.py [--dir .] [--out docs/FDE演示总览.md]
        [--check] [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SCHEMA = "fde.demo.overview/v1"
_GROUP_RE = re.compile(r"^fde-v\d+$")
_TID_RE = re.compile(r"^T-\d{3,6}$")


def _parse_frontmatter(text: str) -> dict:
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def _card_sort_key(cid: str):
    m = re.search(r"(\d+)", str(cid or ""))
    return (0, int(m.group(1)), str(cid)) if m else (1, 0, str(cid))


def _github_slug(title: str) -> str:
    s = str(title or "").strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "-", s)
    return s


def _anchor_exists(text: str, anchor: str) -> bool:
    a = str(anchor or "").strip().lower()
    if not a:
        return True
    for line in text.splitlines():
        m = re.match(r"^#{1,6}\s+(.+?)\s*$", line.strip())
        if not m:
            continue
        title = m.group(1).strip()
        if _github_slug(title) == a:
            return True
        if a in title.lower() and re.search(
                rf"(^|\s|/|\()({re.escape(a)})(\s|$|\)|/|，|,)", title.lower()):
            return True
    return False


def scan_groups(root: Path) -> list:
    """返回按组名排序的 fde-vNN 组列表（done 卡统计 + demo_ref 目标）。"""
    tasks_dir = root / "tasks"
    stats: dict = {}
    if tasks_dir.is_dir():
        for p in sorted(tasks_dir.rglob("T-*.md")):
            if not p.is_file():
                continue
            try:
                rel = p.relative_to(tasks_dir)
            except ValueError:
                continue
            if "archive" in rel.parts:
                continue
            try:
                data = _parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            ser = str(data.get("series") or "").strip()
            if not ser or not _GROUP_RE.match(ser):
                continue
            # 卡面 repo 字段标注归属仓（缺省 hive）；tasks/<repo>/ 子目录兜底
            repo = str(data.get("repo") or "").strip() or (
                rel.parts[0] if len(rel.parts) > 1 else "hive")
            g = stats.setdefault(ser, {"done": 0, "missing": [], "refs": {}})
            if str(data.get("state") or "").strip().lower() != "done":
                continue
            cid = str(data.get("id") or p.stem)
            g["done"] += 1
            ref = str(data.get("demo_ref") or "").strip()
            if not ref:
                g["missing"].append(cid)
                continue
            path_part, _, anchor = ref.partition("#")
            path_part = path_part.strip()
            anchor = anchor.strip()
            g["refs"].setdefault(path_part, []).append(
                {"card": cid, "anchor": anchor, "repo": repo})
    # 补上仅有 Discovery 文档的组
    ddir = root / "discovery"
    if ddir.is_dir():
        for dp in sorted(ddir.glob("*.md")):
            name = dp.stem
            if dp.name.startswith("_") or not _GROUP_RE.match(name):
                continue
            stats.setdefault(name, {"done": 0, "missing": [], "refs": {}})
    out = []
    for ser in sorted(stats):
        g = stats[ser]
        docs = []
        missing_targets = []
        for rel in sorted(g["refs"]):
            refs = g["refs"][rel]
            repos = sorted({r.get("repo") or "hive" for r in refs} | {"hive"})
            candidates = [root]
            siblings_ok = True
            for rp in repos:
                if rp == "hive":
                    continue
                sib = root.parent / rp
                if sib.is_dir():
                    candidates.append(sib)
                else:
                    siblings_ok = False
            found_target = None
            for base in candidates:
                cand = base / rel
                if cand.is_file():
                    found_target = cand
                    break
            all_hive = all(rp == "hive" for rp in repos)
            checked = bool(all_hive or siblings_ok)
            exists = (found_target is not None) if checked else None
            doc = {
                "path": rel,
                "repo": ",".join(sorted(set(repos) - {"hive"})) or "hive",
                "checked": checked,
                "exists": exists,
                "referenced_by": len({r["card"] for r in refs}),
                "anchors": [],
                "anchors_missing": [],
            }
            if rel.lower().endswith(".md"):
                anchors = sorted({r["anchor"] for r in refs if r["anchor"]})
                doc["anchors"] = anchors
                if found_target is not None:
                    text = found_target.read_text(encoding="utf-8", errors="replace")
                    doc["anchors_missing"] = [
                        a for a in anchors if not _anchor_exists(text, a)]
            if checked and not exists:
                missing_targets.append(rel)
            docs.append(doc)
        out.append({
            "series": ser,
            "done": g["done"],
            "covered": g["done"] - len(g["missing"]),
            "missing": sorted(g["missing"], key=_card_sort_key),
            "docs": docs,
            "missing_targets": missing_targets,
        })
    return out


def build_overview(root) -> dict:
    root_p = Path(root).expanduser().resolve()
    return {"schema": SCHEMA, "groups": scan_groups(root_p)}


def render_markdown(data: dict) -> str:
    groups = data.get("groups") or []
    lines = [
        "# FDE 演示总览",
        "",
        "> 由 `python scripts/fde_demo_overview.py --dir . --out docs/FDE演示总览.md` 生成，请勿手改。",
        f"> schema：`{SCHEMA}`；按组汇总 done 卡的 `demo_ref` 演示/验收文档链接、覆盖卡数与缺失清单。",
        "",
    ]
    if not groups:
        lines += ["（暂无 FDE 组）", ""]
        return "\n".join(lines)
    for g in groups:
        done = int(g.get("done") or 0)
        covered = int(g.get("covered") or 0)
        missing = g.get("missing") or []
        lines.append(f"## {g.get('series')}")
        lines.append("")
        lines.append(f"- 覆盖：{covered}/{done} 张 done 卡有 demo_ref；"
                     f"缺失 {len(missing)} 张")
        docs = g.get("docs") or []
        if not docs:
            lines.append("- 演示/验收文档：无")
        else:
            lines.append("- 演示/验收文档：")
            for d in docs:
                if not d.get("checked", True):
                    tag = f"（含 {d.get('repo')} 仓引用，未校验本地存在）"
                elif d.get("exists"):
                    tag = ""
                else:
                    tag = "（目标缺失）"
                extra = ""
                if d.get("anchors"):
                    amiss = d.get("anchors_missing") or []
                    extra = (f"，锚点 {len(d.get('anchors') or [])} 个"
                             f"（缺失 {len(amiss)} 个）")
                lines.append(
                    f"  - `{d.get('path')}`{tag}：被 {d.get('referenced_by', 0)} 张卡引用{extra}")
        if missing:
            lines.append("- 缺失 demo_ref 清单：" + "、".join(
                str(x) for x in missing))
        else:
            lines.append("- 缺失 demo_ref 清单：无")
        lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="跨组 FDE 演示总览生成/校验（fde.demo.overview/v1）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省 .）")
    ap.add_argument("--out", default="docs/FDE演示总览.md",
                    help="总览输出路径（相对协调仓；缺省 docs/FDE演示总览.md）")
    ap.add_argument("--check", action="store_true",
                    help="只校验：总览与当前仓一致且被引用文件/锚点存在")
    ap.add_argument("--json", action="store_true", help="输出 JSON（fde.demo.overview/v1）")
    args = ap.parse_args(argv)

    root = Path(args.dir).expanduser().resolve()
    data = build_overview(root)
    md = render_markdown(data)
    out_path = Path(args.out).expanduser()
    if not out_path.is_absolute():
        out_path = root / out_path
    problems = []
    for g in data["groups"]:
        for t in g.get("missing_targets") or []:
            problems.append(f"{g['series']} demo_ref 目标缺失：{t}")
        for d in g.get("docs") or []:
            for a in d.get("anchors_missing") or []:
                problems.append(
                    f"{g['series']} 锚点缺失：{d['path']}#{a}")

    if args.check:
        if not out_path.is_file():
            problems.append(f"总览文件不存在：{args.out}")
        elif out_path.read_text(encoding="utf-8", errors="replace") != md:
            problems.append("总览与当前仓不一致（请重新生成）")
        if args.json:
            print(json.dumps({"schema": SCHEMA, "ok": not problems,
                              "problems": problems,
                              "groups": data["groups"]},
                             ensure_ascii=False, indent=2))
        else:
            if problems:
                print("演示总览校验未通过：")
                for p in problems:
                    print(f"- {p}")
            else:
                print(f"演示总览校验通过（{len(data['groups'])} 组，"
                      f"{out_path}）")
        return 1 if problems else 0

    if not out_path.parent.exists():
        out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(md.encode("utf-8"))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"已生成 {out_path}（{len(data['groups'])} 组）")
        for p in problems:
            print(f"[WARN] {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
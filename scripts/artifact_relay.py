#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大文件中转：artifact 指针登记与本地/OpenI 搬运（FDE v0.7，T-1631 起）。

大文件（数据集/模型/交付包）不入 git；协调仓 `artifacts/<id>.json` 只保存
`hive.artifact/v1` 指针（sha256 / size / task / kind / backend / state 等），
二进制留在本地磁盘或远端 OpenI 数据集/模型库，随时可查可验。

子命令（本卡 T-1631：指针登记）：
    add <file> --task T-xxxx --kind dataset|model|bundle --name <名>
        [--backend local|openi] [--note <说明>] [--expire-days N]
        [--force] [--json]
    list [--task T-xxxx] [--kind ...] [--state ...] [--backend ...] [--json]
    show <id> [--json]
    verify [<id>] [--json]

全局参数：
    --root DIR   协调仓根（含 tasks/ 与 artifacts/），缺省取环境变量
                 HIVE_ARTIFACT_ROOT 或当前目录 `.`。

退出码：
    0  成功
    1  校验失败（schema/哈希/大小/过期冲突等）
    2  参数或输入不合法（文件不存在/目录/密钥/任务不存在等）
    3  传输失败（push/pull/relay 的网络或后端错误，T-1634 起）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = "hive.artifact/v1"
LIST_SCHEMA = "hive.artifact.list/v1"
VERIFY_SCHEMA = "hive.artifact.verify/v1"

KINDS = ("dataset", "model", "bundle")
BACKENDS = ("local", "openi")
STATES = ("local", "uploaded", "expired")

EXIT_OK = 0
EXIT_CHECK = 1
EXIT_USAGE = 2
EXIT_TRANSFER = 3

ARTIFACTS_DIRNAME = "artifacts"
HASH_CHUNK = 1024 * 1024

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
_TASK_RE = re.compile(r"^T-\d{4,}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

_SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".secret")
_SECRET_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_SECRET_MARKERS = (b"-----BEGIN ", b"PRIVATE KEY-----")


class RelayError(Exception):
    """带退出码的业务错误：main() 统一转成 stderr 文本 + 退出码。"""

    def __init__(self, message: str, code: int = EXIT_USAGE):
        super().__init__(message)
        self.code = int(code)


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_iso(value):
    """ISO8601 → 带时区 datetime；空/非法返回 None。"""
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def sha256_file(path, chunk_size: int = HASH_CHUNK) -> str:
    """流式计算文件 sha256（不整文件读入内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _human_size(n) -> str:
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{int(v)} B" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024.0
    return f"{v:.1f} TB"


def is_secret_name(name: str) -> bool:
    low = str(name or "").lower()
    if low.endswith(_SECRET_SUFFIXES):
        return True
    if low == ".env" or low.startswith(".env."):
        return True
    return low in _SECRET_NAMES


def looks_like_secret_content(path) -> bool:
    """嗅探文件头是否像私钥/密钥材料（只读前 4KB）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    return any(m in head for m in _SECRET_MARKERS)


def slugify(text: str, max_len: int = 48) -> str:
    """名称 → 稳定可读的 ASCII 片段（小写字母/数字/._-，其余转 -）。"""
    s = str(text or "").strip().lower()
    out = []
    for ch in s:
        if ch.isascii() and (ch.isalnum() or ch in "._-"):
            out.append(ch)
        else:
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-._")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-._")
    return slug


def make_artifact_id(task: str, kind: str, name: str) -> str:
    """稳定可读的 artifact id：`t-1631-dataset-mnist`（不含空格/路径分隔符）。

    名称里没有 ASCII 可用字符时退回 task+kind+名字哈希前缀，仍然稳定。
    """
    task_s = str(task or "").strip().lower()
    kind_s = str(kind or "").strip().lower()
    slug = slugify(name)
    if not slug:
        digest = hashlib.sha1(
            f"{task_s}|{kind_s}|{name}".encode("utf-8")).hexdigest()[:8]
        slug = f"art-{digest}"
    aid = f"{task_s}-{kind_s}-{slug}"
    if len(aid) > 96:
        aid = aid[:96].rstrip("-._")
    return aid


def validate_artifact_id(aid: str) -> bool:
    """id 合法性：小写 ASCII、无空格/路径分隔符、不以分隔符开头。"""
    s = str(aid or "")
    return bool(_ID_RE.match(s)) and ".." not in s


def artifacts_dir(root) -> Path:
    return Path(root).expanduser().resolve() / ARTIFACTS_DIRNAME


def pointer_path(root, aid: str) -> Path:
    if not validate_artifact_id(aid):
        raise RelayError(f"非法 artifact id：{aid!r}（只允许小写字母/数字/._-）",
                         EXIT_USAGE)
    return artifacts_dir(root) / f"{aid}.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _dump_json(data, indent: int = 2) -> str:
    return json.dumps(data, ensure_ascii=False, indent=indent) + "\n"


# --------------------------------------------------------------------------- #
# 指针读写与校验
# --------------------------------------------------------------------------- #
def validate_pointer(data) -> list:
    """校验 `hive.artifact/v1` 关键字段与形状，返回问题列表（空 = 合法）。"""
    errs = []
    if not isinstance(data, dict):
        return ["不是 JSON 对象"]
    if str(data.get("schema") or "") != SCHEMA:
        errs.append(f"schema={data.get('schema')!r}（应为 {SCHEMA}）")
    aid = data.get("id")
    if not isinstance(aid, str) or not validate_artifact_id(aid):
        errs.append(f"id={aid!r} 非法（小写 ASCII、不含空格/路径）")
    task = data.get("task")
    if not isinstance(task, str) or not _TASK_RE.match(task):
        errs.append(f"task={task!r} 非法（应形如 T-1631）")
    if data.get("kind") not in KINDS:
        errs.append(f"kind={data.get('kind')!r}（应为 {'/'.join(KINDS)}）")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        errs.append("name 不能为空")
    sha = data.get("sha256")
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        errs.append(f"sha256={sha!r} 不是 64 位小写十六进制")
    size = data.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        errs.append(f"size={size!r} 应为非负整数")
    if data.get("backend") not in BACKENDS:
        errs.append(f"backend={data.get('backend')!r}（应为 {'/'.join(BACKENDS)}）")
    lp = data.get("local_path")
    if not isinstance(lp, str) or not lp.strip():
        errs.append("local_path 不能为空")
    rr = data.get("remote_ref")
    if rr is not None and not isinstance(rr, str):
        errs.append("remote_ref 应为字符串或 null")
    if data.get("state") not in STATES:
        errs.append(f"state={data.get('state')!r}（应为 {'/'.join(STATES)}）")
    if _parse_iso(data.get("created_at")) is None:
        errs.append(f"created_at={data.get('created_at')!r} 不是合法 ISO 时间")
    ea = data.get("expires_at")
    if ea is not None and _parse_iso(ea) is None:
        errs.append(f"expires_at={ea!r} 不是合法 ISO 时间")
    if data.get("note") is not None and not isinstance(data.get("note"), str):
        errs.append("note 应为字符串")
    return errs


def load_pointer_file(path: Path):
    """读指针文件 → (data 或 None, errs)。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"读不到指针文件：{exc}"]
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, [f"不是合法 JSON：{exc}"]
    return data, validate_pointer(data)


def load_pointer(root, aid: str):
    """按 id 读指针；不存在抛 RelayError(EXIT_CHECK)。"""
    p = pointer_path(root, aid)
    if not p.is_file():
        raise RelayError(f"artifact 不存在：{aid}", EXIT_CHECK)
    data, errs = load_pointer_file(p)
    if errs:
        raise RelayError(f"artifact 指针损坏（{aid}）：{'；'.join(errs)}",
                         EXIT_CHECK)
    return data


def save_pointer(root, data: dict) -> Path:
    p = pointer_path(root, data["id"])
    _atomic_write_text(p, _dump_json(data))
    return p


def iter_pointer_files(root) -> list:
    d = artifacts_dir(root)
    if not d.is_dir():
        return []
    return sorted(p for p in d.glob("*.json") if p.is_file())


def _task_exists(root, task: str) -> bool:
    return (Path(root).expanduser().resolve() / "tasks" / f"{task}.md").is_file()


# --------------------------------------------------------------------------- #
# 子命令：add / list / show / verify
# --------------------------------------------------------------------------- #
def _check_add_file(file_arg: str) -> Path:
    raw = str(file_arg or "").strip()
    if not raw:
        raise RelayError("缺少文件路径", EXIT_USAGE)
    p = Path(raw).expanduser()
    if not p.exists():
        raise RelayError(f"文件不存在：{raw}", EXIT_USAGE)
    if p.is_dir():
        raise RelayError(f"拒绝登记目录：{raw}（只登记单个普通文件）", EXIT_USAGE)
    if not p.is_file():
        raise RelayError(f"不是普通文件：{raw}", EXIT_USAGE)
    rp = p.resolve()
    if any(part == ".git" for part in rp.parts):
        raise RelayError(f"拒绝登记 .git 内文件：{raw}", EXIT_USAGE)
    if is_secret_name(rp.name) or looks_like_secret_content(rp):
        raise RelayError(
            f"拒绝登记疑似密钥/凭据文件：{rp.name}（大文件指针不存密钥）", EXIT_USAGE)
    return rp


def cmd_add(args) -> int:
    root = args.root
    task = str(args.task or "").strip()
    if not _TASK_RE.match(task):
        raise RelayError(f"任务号非法：{task!r}（应形如 T-1631）", EXIT_USAGE)
    if not _task_exists(root, task):
        raise RelayError(f"任务不存在：{task}（缺 tasks/{task}.md）", EXIT_USAGE)
    name = str(args.name or "").strip()
    if not name:
        raise RelayError("缺少 --name", EXIT_USAGE)
    kind = str(args.kind or "").strip()
    if kind not in KINDS:
        raise RelayError(f"kind 非法：{kind!r}（应为 {'/'.join(KINDS)}）", EXIT_USAGE)
    backend = str(args.backend or "local").strip() or "local"
    if backend not in BACKENDS:
        raise RelayError(
            f"backend 非法：{backend!r}（应为 {'/'.join(BACKENDS)}）", EXIT_USAGE)
    expire_days = args.expire_days
    if expire_days is not None and int(expire_days) <= 0:
        raise RelayError(f"--expire-days 必须为正整数：{expire_days}", EXIT_USAGE)

    path = _check_add_file(args.file)
    sha = sha256_file(path)
    size = path.stat().st_size
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).astimezone()
    now = datetime.now(timezone.utc).astimezone()
    now_s = now.isoformat(timespec="seconds")
    expires_at = None
    if expire_days is not None:
        expires_at = (now + timedelta(days=int(expire_days))).isoformat(
            timespec="seconds")

    aid = make_artifact_id(task, kind, name)
    target = pointer_path(root, aid)
    existed = target.is_file()
    if existed:
        old, errs = load_pointer_file(target)
        if errs:
            if not args.force:
                raise RelayError(
                    f"已有同名 artifact 指针损坏：{aid}（{'；'.join(errs)}）；"
                    f"确认覆盖请加 --force", EXIT_CHECK)
            old = None
        if isinstance(old, dict) and old.get("sha256") == sha \
                and old.get("size") == size and old.get("task") == task \
                and old.get("kind") == kind and old.get("name") == name:
            # 幂等：同 id + 同内容重复 add 不重写 created_at
            result = {"ok": True, "existed": True, "updated": False,
                      "pointer": old, "pointer_path": str(target)}
            return _print_add(result, args)
        if not args.force:
            old_sha = (old or {}).get("sha256") if isinstance(old, dict) else None
            raise RelayError(
                f"同名 artifact 已存在且内容不同：{aid}"
                f"（已有 sha256={old_sha}，本次 sha256={sha}）；"
                f"如确需改指针请加 --force", EXIT_CHECK)
        created_at = now_s
        if isinstance(old, dict) and old.get("created_at"):
            created_at = old["created_at"]
        updated = True
    else:
        created_at = now_s
        updated = False

    data = {
        "schema": SCHEMA,
        "id": aid,
        "task": task,
        "kind": kind,
        "name": name,
        "sha256": sha,
        "size": size,
        "backend": backend,
        "local_path": str(path),
        "remote_ref": None,
        "remote_name": None,
        "state": "local",
        "created_at": created_at,
        "expires_at": expires_at,
        "mtime": mtime.isoformat(timespec="seconds"),
        "note": str(args.note or ""),
    }
    if updated:
        data["updated_at"] = now_s
    errs = validate_pointer(data)
    if errs:  # pragma: no cover - 防御：自身生成的指针必须合法
        raise RelayError(f"内部错误：生成的指针不合法：{'；'.join(errs)}", EXIT_CHECK)
    save_pointer(root, data)
    result = {"ok": True, "existed": existed, "updated": updated,
              "pointer": data, "pointer_path": str(target)}
    return _print_add(result, args)


def _print_add(result: dict, args) -> int:
    if args.json:
        print(_dump_json(result).rstrip("\n"))
    else:
        ptr = result["pointer"]
        verb = "已更新" if result.get("updated") else (
            "已存在（幂等）" if result.get("existed") else "已登记")
        print(f"{verb} artifact {ptr['id']}：{ptr['kind']}「{ptr['name']}」"
              f" sha256={ptr['sha256'][:16]}… size={ptr['size']} "
              f"({_human_size(ptr['size'])}) state={ptr['state']}")
        print(f"指针文件：{result['pointer_path']}")
    return EXIT_OK


def cmd_list(args) -> int:
    root = args.root
    items = []
    for p in iter_pointer_files(root):
        data, errs = load_pointer_file(p)
        if errs or not isinstance(data, dict):
            data = {"id": p.stem, "task": "", "kind": "", "name": "",
                    "sha256": "", "size": 0, "backend": "", "state": "invalid",
                    "error": "；".join(errs)}
        if args.task and str(data.get("task") or "") != args.task:
            continue
        if args.kind and str(data.get("kind") or "") != args.kind:
            continue
        if args.state and str(data.get("state") or "") != args.state:
            continue
        if args.backend and str(data.get("backend") or "") != args.backend:
            continue
        items.append(data)
    items.sort(key=lambda x: str(x.get("id") or ""))
    if args.json:
        print(_dump_json({"schema": LIST_SCHEMA, "count": len(items),
                          "artifacts": items}).rstrip("\n"))
    else:
        if not items:
            print("（没有已登记的 artifact）")
        else:
            for it in items:
                print(f"{it.get('id')}\t{it.get('state')}\t{it.get('kind')}\t"
                      f"{it.get('size')}\t{it.get('backend')}\t{it.get('task')}\t"
                      f"{it.get('name')}")
    return EXIT_OK


def cmd_show(args) -> int:
    data = load_pointer(args.root, args.id)
    if args.json:
        print(_dump_json(data).rstrip("\n"))
    else:
        for key in ("id", "task", "kind", "name", "sha256", "size", "backend",
                    "local_path", "remote_ref", "remote_name", "state",
                    "created_at", "expires_at", "mtime", "note"):
            if key in data:
                print(f"{key}: {data.get(key)}")
    return EXIT_OK


def verify_one(p: Path, data) -> dict:
    """校验单张指针：schema + 本地文件（存在时）sha/size + 过期标记。"""
    problems = []
    expired = False
    file_exists = None
    aid = p.stem if not isinstance(data, dict) else str(data.get("id") or p.stem)
    errs = validate_pointer(data)
    if errs:
        return {"id": aid, "path": str(p), "ok": False, "state": "invalid",
                "expired": False, "file_exists": None, "problems": errs,
                "detail": "指针 schema 不合法"}
    ea = _parse_iso(data.get("expires_at"))
    if ea is not None and ea <= datetime.now(timezone.utc):
        expired = True
    lp = Path(str(data.get("local_path") or ""))
    state = str(data.get("state") or "")
    if lp.is_file():
        file_exists = True
        try:
            actual_sha = sha256_file(lp)
            actual_size = lp.stat().st_size
        except OSError as exc:
            problems.append(f"本地文件读取失败：{exc}")
        else:
            if actual_size != data.get("size"):
                problems.append(
                    f"size 不一致：指针 {data.get('size')}，实际 {actual_size}")
            if actual_sha != data.get("sha256"):
                problems.append(
                    f"sha256 不一致：指针 {str(data.get('sha256'))[:16]}…，"
                    f"实际 {actual_sha[:16]}…")
    else:
        file_exists = False
        if state == "local":
            problems.append(f"本地文件不存在：{lp}")
    detail = "通过" if not problems else "；".join(problems)
    if expired and not problems:
        detail = "通过（已过期：expires_at=" + str(data.get("expires_at")) + "）"
    return {"id": aid, "path": str(p), "ok": not problems, "state": state,
            "expired": expired, "file_exists": file_exists,
            "problems": problems, "detail": detail}


def cmd_verify(args) -> int:
    root = args.root
    files = []
    if args.id:
        p = pointer_path(root, args.id)
        if not p.is_file():
            raise RelayError(f"artifact 不存在：{args.id}", EXIT_CHECK)
        files = [p]
    else:
        files = iter_pointer_files(root)
    items = []
    for p in files:
        data, errs = load_pointer_file(p)
        if errs and data is not None:
            # 已读到 JSON 但 schema 不合法：逐项报告
            items.append(verify_one(p, data))
        elif errs:
            items.append({"id": p.stem, "path": str(p), "ok": False,
                          "state": "invalid", "expired": False,
                          "file_exists": None, "problems": errs,
                          "detail": "；".join(errs)})
        else:
            items.append(verify_one(p, data))
    failed = [it for it in items if not it["ok"]]
    expired_ids = [it["id"] for it in items if it.get("expired")]
    result = {
        "schema": VERIFY_SCHEMA,
        "ok": not failed,
        "checked": len(items),
        "failed": len(failed),
        "expired": expired_ids,
        "items": items,
    }
    if args.json:
        print(_dump_json(result).rstrip("\n"))
    else:
        print(f"artifact 校验：检查 {len(items)} 个，失败 {len(failed)} 个，"
              f"过期 {len(expired_ids)} 个")
        for it in items:
            tag = "OK  " if it["ok"] else "FAIL"
            exp = " [过期]" if it.get("expired") else ""
            print(f"[{tag}] {it['id']}  state={it.get('state')}{exp}  "
                  f"{it.get('detail')}")
    return EXIT_OK if result["ok"] else EXIT_CHECK


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    default_root = os.environ.get("HIVE_ARTIFACT_ROOT") or "."
    ap = argparse.ArgumentParser(
        prog="artifact_relay.py",
        description="大文件中转：artifact 指针登记（hive.artifact/v1）")
    ap.add_argument("--root", default=default_root,
                    help="协调仓根（含 tasks/ 与 artifacts/），缺省 .")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="登记一个本地大文件为 artifact 指针")
    p_add.add_argument("file", help="本地文件路径（大文件本体不进 git）")
    p_add.add_argument("--task", required=True, help="任务号，如 T-1631")
    p_add.add_argument("--kind", required=True, choices=list(KINDS))
    p_add.add_argument("--name", required=True, help="可读名称")
    p_add.add_argument("--backend", default="local", choices=list(BACKENDS))
    p_add.add_argument("--note", default="", help="备注")
    p_add.add_argument("--expire-days", type=int, default=None,
                       help="过期天数（正整数）；缺省永不过期")
    p_add.add_argument("--force", action="store_true",
                       help="同 id 内容不同/指针损坏时允许覆盖重写")
    p_add.add_argument("--json", action="store_true")
    p_add.set_defaults(func=cmd_add)

    p_list = sub.add_parser("list", help="列出已登记的 artifact 指针")
    p_list.add_argument("--task", default="")
    p_list.add_argument("--kind", default="", choices=[""] + list(KINDS))
    p_list.add_argument("--state", default="", choices=[""] + list(STATES))
    p_list.add_argument("--backend", default="", choices=[""] + list(BACKENDS))
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="查看单个 artifact 指针")
    p_show.add_argument("id")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=cmd_show)

    p_verify = sub.add_parser("verify", help="校验指针 schema 与本地文件 sha/size")
    p_verify.add_argument("id", nargs="?", default="", help="缺省校验全部")
    p_verify.add_argument("--json", action="store_true")
    p_verify.set_defaults(func=cmd_verify)

    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except RelayError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())

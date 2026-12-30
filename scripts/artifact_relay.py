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

本卡 T-1632 新增（本地分片中转）：
    stage <id|file> --dest DIR [--chunk-size N] [--resume] [--json]
        流式分块复制到 DIR/.staging/<id>.part + <id>.meta.json，中断后
        --resume 从已写偏移续传，完成后校验 sha256/size 并原子重命名；
    fetch <id> --dest DIR --backend local [--chunk-size N] [--json]
        从登记 local_path 校验后分片复制到 DIR（等价 stage 的登记指针版）。

本卡 T-1634 新增（OpenI push/pull 与状态迁移）：
    push <id> --backend openi [--dataset-name 名 | --model-name 名]
         [--dry-run] [--force] [--json]
        调 openi_backend 上传本地文件；成功后指针 state local→uploaded 并写
        remote_ref/remote_name/uploaded_at/backend=openi；已 uploaded 且
        remote_ref 存在时幂等跳过（--force 重传）；失败保留 local 并输出原因；
    pull <id> --dest DIR --backend openi [--json]
        从 OpenI 拉回：先下载到 DIR/.staging/.pull-* 临时目录，独立复核
        sha256/size 通过后原子改名到 DIR/<远端文件名>；目标已存在不同内容拒绝。

本卡 T-1636 新增（清理与缓存 GC）：
    prune [--expired] [--keep-days N] [--dry-run|--apply] [--json]
        默认 dry-run 只列候选；--apply 把命中指针 state 标记为 expired
        （写 expired_at/expire_reason），不删记录、不删远端/本地文件；
    gc --dir DIR [--max-age-days N] [--dry-run|--apply] [--json]
        仅清 DIR/.staging 下带本工具标记（hive.artifact.staging/v1）且超龄的
        .part/.meta.json，以及缓存目录（hive.openi.cache/v1）中无指针引用
        （sha256 不在 artifacts/*.json 里）的条目；拒绝清理仓库根目录，
        非本工具标记文件一律不动（记 skipped_untracked）。

本卡 T-1637 新增（SCNet→OpenI 一键中转编排）：
    relay <file> --task T-xxxx --kind dataset|model --name <名> --to openi
          [--staging DIR] [--note 说明] [--expire-days N] [--chunk-size N]
          [--dataset-name 名 | --model-name 名] [--resume] [--dry-run]
          [--out FILE] [--json]
        串联 add → stage(local) → push(openi) → verify；输出交接 JSON
        （schema hive.artifact.handoff/v1：artifact_id,task,kind,name,sha256,
        size,backend,remote_ref,download_cmd,openi_url_info,status）；
        任一步失败即停：add 失败 exit 2/1，stage/verify 失败 exit 1，
        push 传输失败 exit 3（配置/缺 token exit 2），并保留已 staging 断点；
        --dry-run 零副作用（不写指针/不落盘/不上传），status=dry_run。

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
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = "hive.artifact/v1"
LIST_SCHEMA = "hive.artifact.list/v1"
VERIFY_SCHEMA = "hive.artifact.verify/v1"
STAGING_SCHEMA = "hive.artifact.staging/v1"
STAGE_SCHEMA = "hive.artifact.stage/v1"
FETCH_SCHEMA = "hive.artifact.fetch/v1"
PUSH_SCHEMA = "hive.artifact.push/v1"
PULL_SCHEMA = "hive.artifact.pull/v1"
PRUNE_SCHEMA = "hive.artifact.prune/v1"
GC_SCHEMA = "hive.artifact.gc/v1"
HANDOFF_SCHEMA = "hive.artifact.handoff/v1"
OPENI_CACHE_SCHEMA = "hive.openi.cache/v1"
AUDIT_SCHEMA = "hive.artifact.audit/v1"

STAGING_DIRNAME = ".staging"
DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_GC_MAX_AGE_DAYS = 7.0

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
    return _print_add(_do_add(args), args)


def _do_add(args) -> dict:
    """登记一个本地大文件为 artifact 指针（不打印，返回结果 dict）。"""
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
            return {"ok": True, "existed": True, "updated": False,
                    "pointer": old, "pointer_path": str(target)}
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
    return {"ok": True, "existed": existed, "updated": updated,
            "pointer": data, "pointer_path": str(target)}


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
# 本地分片中转：stage / fetch --backend local（T-1632）
# --------------------------------------------------------------------------- #
class _StageInterrupted(Exception):
    """测试钩子：模拟写盘中段中断，留下 .part + .meta.json 供 --resume。"""


def _unlink_quiet(path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def _chunk_size_arg(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise RelayError(f"--chunk-size 非法：{value!r}", EXIT_USAGE)
    if n <= 0:
        raise RelayError(f"--chunk-size 必须为正整数：{value}", EXIT_USAGE)
    return n


def _require_dest(dest) -> Path:
    raw = str(dest or "").strip()
    if not raw:
        raise RelayError("缺少 --dest DIR", EXIT_USAGE)
    p = Path(raw).expanduser()
    if p.exists() and not p.is_dir():
        raise RelayError(f"--dest 不是目录：{raw}", EXIT_USAGE)
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def _safe_dest_name(name: str, fallback: str) -> str:
    """落盘文件名只取 basename，拒绝空名/`.`/`..`/盘符/路径分隔符。"""
    raw = str(name or "").replace("\\", "/")
    base = raw.rsplit("/", 1)[-1].strip()
    if not base or base in (".", "..") or ":" in base or "\x00" in base:
        return fallback
    return base


def _staging_paths(dest_root: Path, key: str):
    st = Path(dest_root) / STAGING_DIRNAME
    return st, st / f"{key}.part", st / f"{key}.meta.json"


def _write_staging_meta(meta_path: Path, meta: dict) -> None:
    _atomic_write_text(meta_path, _dump_json(meta))


def _read_staging_meta(meta_path: Path):
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != STAGING_SCHEMA:
        return None
    return data


def _check_stage_key(key: str) -> str:
    if not validate_artifact_id(key):
        raise RelayError(
            f"非法 staging id：{key!r}（只允许小写字母/数字/._-）", EXIT_USAGE)
    return key


def _resolve_stage_source(root, target: str) -> dict:
    """stage 的 <id|file> → {key, source, sha256, size}。

    已登记 id 用指针的 local_path 与预期 sha/size；否则按文件路径现场计算。
    """
    raw = str(target or "").strip()
    if not raw:
        raise RelayError("缺少 <id|file>", EXIT_USAGE)
    if validate_artifact_id(raw) and pointer_path(root, raw).is_file():
        ptr = load_pointer(root, raw)
        src = Path(str(ptr["local_path"]))
        if not src.is_file():
            raise RelayError(f"artifact 本地文件不存在：{src}", EXIT_CHECK)
        return {"key": raw, "source": src.resolve(),
                "sha256": str(ptr["sha256"]), "size": int(ptr["size"]),
                "pointer": ptr}
    p = Path(raw).expanduser()
    if p.exists() or p.is_absolute() or any(s in raw for s in ("/", "\\")):
        if not p.exists():
            raise RelayError(f"文件不存在：{raw}", EXIT_USAGE)
        if p.is_dir():
            raise RelayError(f"拒绝 stage 目录：{raw}（只支持单个普通文件）",
                             EXIT_USAGE)
        if not p.is_file():
            raise RelayError(f"不是普通文件：{raw}", EXIT_USAGE)
        rp = p.resolve()
        if is_secret_name(rp.name) or looks_like_secret_content(rp):
            raise RelayError(f"拒绝 stage 疑似密钥/凭据文件：{rp.name}",
                             EXIT_USAGE)
        sha = sha256_file(rp)
        size = rp.stat().st_size
        # 文件恰好登记过 → 沿用登记 id，并核对内容一致
        for pf in iter_pointer_files(root):
            data, errs = load_pointer_file(pf)
            if errs or not isinstance(data, dict):
                continue
            try:
                same = Path(str(data.get("local_path"))).resolve() == rp
            except OSError:
                same = False
            if same:
                if data.get("sha256") != sha or data.get("size") != size:
                    raise RelayError(
                        f"校验失败：文件与已登记指针 {data.get('id')} 的 "
                        f"sha256/size 不一致", EXIT_CHECK)
                return {"key": str(data["id"]), "source": rp,
                        "sha256": sha, "size": size, "pointer": data}
        slug = slugify(rp.name, max_len=40) or hashlib.sha1(
            str(rp).encode("utf-8")).hexdigest()[:8]
        key = _check_stage_key(f"file-{slug}")
        return {"key": key, "source": rp, "sha256": sha, "size": size,
                "pointer": None}
    raise RelayError(f"artifact 或文件不存在：{raw}", EXIT_CHECK)


def _stage_copy(key: str, source: Path, dest_root: Path, expected_sha: str,
                expected_size: int, chunk_size: int, resume: bool,
                orig_name: str, stop_after_chunks=None,
                schema: str = STAGE_SCHEMA) -> dict:
    """流式分块复制 source → DEST/.staging/<key>.part，校验后原子改名。"""
    _check_stage_key(key)
    st_dir, part, meta_path = _staging_paths(dest_root, key)
    st_dir.mkdir(parents=True, exist_ok=True)
    now = _now_iso()
    meta = None
    offset = 0
    if resume:
        old = _read_staging_meta(meta_path)
        try:
            old_bw = int(old.get("bytes_written")) if isinstance(old, dict) else -1
        except (TypeError, ValueError):
            old_bw = -1
        if (isinstance(old, dict) and part.is_file()
                and old.get("id") == key
                and old.get("sha256") == expected_sha
                and int(old.get("size", -1)) == int(expected_size)
                and str(old.get("source")) == str(source)
                and 0 <= old_bw <= part.stat().st_size):
            offset = old_bw
            meta = old
    if meta is None:
        offset = 0
        meta = {
            "schema": STAGING_SCHEMA,
            "id": key,
            "source": str(source),
            "sha256": expected_sha,
            "size": int(expected_size),
            "chunk_size": int(chunk_size),
            "bytes_written": 0,
            "resumed_from": 0,
            "created_at": now,
            "updated_at": now,
        }
        with open(part, "wb"):
            pass
        _write_staging_meta(meta_path, meta)
    else:
        meta["resumed_from"] = offset
        meta["chunk_size"] = int(chunk_size)
        meta["updated_at"] = now

    try:
        with open(part, "r+b") as out_f, open(source, "rb") as in_f:
            out_f.seek(offset)
            out_f.truncate(offset)
            in_f.seek(offset)
            done_chunks = 0
            while True:
                block = in_f.read(chunk_size)
                if not block:
                    break
                out_f.write(block)
                out_f.flush()
                offset += len(block)
                done_chunks += 1
                meta["bytes_written"] = offset
                meta["updated_at"] = _now_iso()
                _write_staging_meta(meta_path, meta)
                if stop_after_chunks is not None \
                        and done_chunks >= int(stop_after_chunks):
                    raise _StageInterrupted(
                        f"测试中断：已写 {offset}/{expected_size} 字节")
    except _StageInterrupted:
        raise
    except OSError as exc:
        raise RelayError(f"分片复制失败（已写 {offset} 字节，可 --resume 续传）：{exc}",
                         EXIT_TRANSFER) from exc

    actual_size = part.stat().st_size
    hash_block = max(4096, min(int(chunk_size), HASH_CHUNK))
    actual_sha = sha256_file(part, chunk_size=hash_block)
    chunks = (int(expected_size) + chunk_size - 1) // chunk_size
    resumed_from = int(meta.get("resumed_from") or 0)
    if actual_size != int(expected_size) or actual_sha != expected_sha:
        # 毒临时文件不留：校验失败即清理 part/meta
        _unlink_quiet(part)
        _unlink_quiet(meta_path)
        raise RelayError(
            f"校验失败：期望 sha256={expected_sha[:16]}… size={expected_size}，"
            f"实际 sha256={actual_sha[:16]}… size={actual_size}（已清理临时文件）",
            EXIT_CHECK)

    target = Path(dest_root) / _safe_dest_name(orig_name, key)
    summary = {
        "ok": True, "schema": schema, "id": key, "source": str(source),
        "dest": str(target), "bytes": int(expected_size),
        "sha256": expected_sha, "verified": True, "chunks": chunks,
        "chunk_size": int(chunk_size), "resumed_from": resumed_from,
        "already": False,
    }
    if target.exists():
        same = (target.is_file() and target.stat().st_size == expected_size
                and sha256_file(target, chunk_size=hash_block) == expected_sha)
        if not same:
            _unlink_quiet(part)
            _unlink_quiet(meta_path)
            raise RelayError(
                f"目标已存在且内容不同，拒绝覆盖：{target}", EXIT_CHECK)
        _unlink_quiet(part)
        _unlink_quiet(meta_path)
        summary["already"] = True
        return summary
    try:
        os.replace(part, target)
    except OSError as exc:
        raise RelayError(f"原子重命名失败：{exc}", EXIT_TRANSFER) from exc
    _unlink_quiet(meta_path)
    return summary


def cmd_stage(args) -> int:
    dest = _require_dest(args.dest)
    chunk_size = _chunk_size_arg(args.chunk_size)
    src = _resolve_stage_source(args.root, args.target)
    try:
        res = _stage_copy(
            key=src["key"], source=src["source"], dest_root=dest,
            expected_sha=src["sha256"], expected_size=src["size"],
            chunk_size=chunk_size, resume=bool(args.resume),
            orig_name=src["source"].name, schema=STAGE_SCHEMA)
    except _StageInterrupted as exc:  # pragma: no cover - 仅测试直调内部函数
        print(f"错误：{exc}", file=sys.stderr)
        return EXIT_TRANSFER
    if args.json:
        print(_dump_json(res).rstrip("\n"))
    else:
        verb = "已存在（幂等）" if res.get("already") else "已完成 staging"
        print(f"{verb}：{res['id']} → {res['dest']}"
              f"（{res['bytes']} 字节 / {res['chunks']} 块，"
              f"续传起点 {res['resumed_from']}，sha256 校验通过）")
    return EXIT_OK


def cmd_fetch(args) -> int:
    backend = str(args.backend or "local").strip() or "local"
    if backend != "local":
        raise RelayError(
            f"fetch 仅支持 --backend local（openi 后端请用 pull）：{backend}",
            EXIT_USAGE)
    ptr = load_pointer(args.root, args.id)
    if ptr.get("backend") != "local":
        raise RelayError(
            f"artifact {args.id} 的 backend={ptr.get('backend')!r} 不是 local；"
            f"请用 pull --backend openi（T-1634）", EXIT_CHECK)
    src = Path(str(ptr["local_path"]))
    if not src.is_file():
        raise RelayError(f"本地文件不存在：{src}", EXIT_CHECK)
    actual_sha = sha256_file(src)
    actual_size = src.stat().st_size
    if actual_sha != ptr["sha256"] or actual_size != ptr["size"]:
        raise RelayError(
            f"校验失败：本地文件与指针不一致（期望 sha256={str(ptr['sha256'])[:16]}… "
            f"size={ptr['size']}，实际 sha256={actual_sha[:16]}… "
            f"size={actual_size}）", EXIT_CHECK)
    dest = _require_dest(args.dest)
    chunk_size = _chunk_size_arg(args.chunk_size)
    res = _stage_copy(
        key=args.id, source=src.resolve(), dest_root=dest,
        expected_sha=str(ptr["sha256"]), expected_size=int(ptr["size"]),
        chunk_size=chunk_size, resume=False, orig_name=src.name,
        schema=FETCH_SCHEMA)
    res["backend"] = "local"
    if args.json:
        print(_dump_json(res).rstrip("\n"))
    else:
        verb = "已存在（幂等）" if res.get("already") else "已拉取"
        print(f"{verb} {res['id']} → {res['dest']}（{res['bytes']} 字节 / "
              f"{res['chunks']} 块，sha256 校验通过）")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# OpenI push / pull 与状态迁移（T-1634）
# --------------------------------------------------------------------------- #
def _load_openi_backend(dry_run: bool = False,
                        chunk_size: int = DEFAULT_CHUNK_SIZE):
    """加载同目录 openi_backend.py 的 create_backend（测试可 monkeypatch）。"""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import openi_backend  # noqa: E402
    return openi_backend.create_backend(
        dry_run=bool(dry_run), chunk_size=int(chunk_size))


def _error_exit_code(exc) -> int:
    code = getattr(exc, "exit_code", EXIT_TRANSFER)
    if isinstance(code, int) and code in (EXIT_CHECK, EXIT_USAGE, EXIT_TRANSFER):
        return code
    return EXIT_TRANSFER


def _remote_filename(ref: str, fallback: str) -> str:
    raw = str(ref or "").split("?", 1)[0].rstrip("/")
    seg = raw.rsplit("/", 1)[-1] if "/" in raw else raw
    return _safe_dest_name(seg, fallback)


def _print_push(out: dict, args) -> None:
    if args.json:
        print(_dump_json(out).rstrip("\n"))
        return
    if out.get("skipped"):
        print(f"已上传（幂等跳过）：{out['id']} → {out['remote_ref']}")
    elif out.get("dry_run"):
        print(f"push 计划（dry-run，不传数据）：{out['id']} → {out['remote_ref']}")
    else:
        print(f"已推送到 OpenI：{out['id']} → {out['remote_ref']}"
              f"（state={out.get('state')}, remote_name={out.get('remote_name')}）")


def _print_pull(out: dict, args) -> None:
    if args.json:
        print(_dump_json(out).rstrip("\n"))
        return
    verb = "已存在（幂等）" if out.get("already") else "已拉取并校验"
    print(f"{verb} {out['id']} → {out.get('path')}"
          f"（{out.get('bytes')} 字节，sha256 校验通过，remote_ref={out.get('remote_ref')}）")


def cmd_push(args) -> int:
    root = args.root
    backend_name = str(args.backend or "openi").strip() or "openi"
    if backend_name != "openi":
        raise RelayError(
            f"push 仅支持 --backend openi（本地中转请用 stage）：{backend_name}",
            EXIT_USAGE)
    if args.dataset_name and args.model_name:
        raise RelayError("--dataset-name 与 --model-name 只能给一个", EXIT_USAGE)
    ptr = load_pointer(root, args.id)
    kind = str(ptr.get("kind"))
    if kind == "model" and args.dataset_name:
        raise RelayError("model 类型指针请用 --model-name（或省略用指针 name）",
                         EXIT_USAGE)
    if kind != "model" and args.model_name:
        raise RelayError(f"{kind} 类型指针请用 --dataset-name（或省略用指针 name）",
                         EXIT_USAGE)
    remote_name = str(
        args.model_name or args.dataset_name or ptr.get("name") or "").strip()
    if not remote_name:
        raise RelayError("缺少远端名称（--dataset-name/--model-name 或指针 name）",
                         EXIT_USAGE)
    old_state = str(ptr.get("state") or "local")

    # 幂等：已 uploaded 且 remote_ref 存在 → 跳过（--force 重传）
    if old_state == "uploaded" and ptr.get("remote_ref") and not args.force:
        out = {"ok": True, "schema": PUSH_SCHEMA, "id": ptr["id"],
               "skipped": True, "reason": "already_uploaded",
               "state": "uploaded", "backend": "openi",
               "remote_ref": ptr["remote_ref"],
               "remote_name": ptr.get("remote_name"),
               "uploaded_at": ptr.get("uploaded_at")}
        _print_push(out, args)
        return EXIT_OK

    src = Path(str(ptr.get("local_path") or ""))
    if not src.is_file():
        msg = (f"本地文件不存在，无法 push（指针保持 {old_state}）：{src}")
        if args.json:
            print(_dump_json({"ok": False, "schema": PUSH_SCHEMA, "id": ptr["id"],
                              "state": old_state, "error": msg,
                              "error_code": "missing_local_file"}).rstrip("\n"))
        raise RelayError(msg, EXIT_CHECK)
    chunk_size = _chunk_size_arg(args.chunk_size)
    actual_sha = sha256_file(src, chunk_size=min(HASH_CHUNK, chunk_size))
    actual_size = src.stat().st_size
    if actual_sha != ptr.get("sha256") or actual_size != ptr.get("size"):
        msg = (f"校验失败：本地文件与指针不一致（指针保持 {old_state}）；"
               f"期望 sha256={str(ptr.get('sha256'))[:16]}… size={ptr.get('size')}，"
               f"实际 sha256={actual_sha[:16]}… size={actual_size}")
        if args.json:
            print(_dump_json({"ok": False, "schema": PUSH_SCHEMA, "id": ptr["id"],
                              "state": old_state, "error": msg,
                              "error_code": "checksum_mismatch"}).rstrip("\n"))
        raise RelayError(msg, EXIT_CHECK)

    meta = {"artifact_id": ptr["id"], "task": ptr.get("task"), "kind": kind,
            "sha256": ptr["sha256"], "size": ptr["size"]}
    try:
        backend = _load_openi_backend(dry_run=bool(args.dry_run),
                                      chunk_size=chunk_size)
        if kind == "model":
            ref = backend.upload_model(str(src), remote_name, meta=meta)
        else:
            ref = backend.upload_dataset(str(src), remote_name, meta=meta)
    except Exception as exc:  # noqa: BLE001 - 失败保留原状态并给可诊断原因
        code = _error_exit_code(exc)
        msg = f"OpenI 上传失败（指针保持 {old_state}，可诊断后重试）：{exc}"
        if args.json:
            print(_dump_json({"ok": False, "schema": PUSH_SCHEMA, "id": ptr["id"],
                              "state": old_state, "error": msg,
                              "error_code": str(getattr(exc, "code", "error"))}
                             ).rstrip("\n"))
        print(f"错误：{msg}", file=sys.stderr)
        return code

    if args.dry_run:
        out = {"ok": True, "schema": PUSH_SCHEMA, "id": ptr["id"],
               "dry_run": True, "state": old_state, "backend": "openi",
               "remote_ref": str(ref), "remote_name": remote_name,
               "plan": getattr(backend, "last_plan", None)}
        _print_push(out, args)
        return EXIT_OK

    now = _now_iso()
    ptr["backend"] = "openi"
    ptr["state"] = "uploaded"
    ptr["remote_ref"] = str(ref)
    ptr["remote_name"] = remote_name
    ptr["uploaded_at"] = now
    save_pointer(root, ptr)
    out = {"ok": True, "schema": PUSH_SCHEMA, "id": ptr["id"],
           "skipped": False, "state": "uploaded", "backend": "openi",
           "remote_ref": str(ref), "remote_name": remote_name,
           "uploaded_at": now, "bytes": ptr["size"], "sha256": ptr["sha256"]}
    _print_push(out, args)
    return EXIT_OK


def cmd_pull(args) -> int:
    root = args.root
    backend_name = str(args.backend or "openi").strip() or "openi"
    if backend_name != "openi":
        raise RelayError(
            f"pull 仅支持 --backend openi（本地复制请用 fetch）：{backend_name}",
            EXIT_USAGE)
    ptr = load_pointer(root, args.id)
    ref = str(ptr.get("remote_ref") or "").strip()
    if not ref:
        raise RelayError(
            f"artifact {args.id} 尚未 push 到 OpenI（缺 remote_ref）；请先 push",
            EXIT_CHECK)
    dest = _require_dest(args.dest)
    chunk_size = _chunk_size_arg(args.chunk_size)
    hash_block = min(HASH_CHUNK, chunk_size)
    final_name = _remote_filename(ref, ptr["id"])
    final = dest / final_name
    if final.exists() and not final.is_file():
        raise RelayError(f"目标已存在且不是普通文件：{final}", EXIT_CHECK)
    if final.is_file():
        if (final.stat().st_size == ptr.get("size")
                and sha256_file(final, chunk_size=hash_block) == ptr.get("sha256")):
            out = {"ok": True, "schema": PULL_SCHEMA, "id": ptr["id"],
                   "already": True, "path": str(final), "bytes": ptr["size"],
                   "sha256": ptr["sha256"], "verified": True,
                   "remote_ref": ref, "backend": "openi",
                   "state": ptr.get("state"), "cache_hit": False}
            _print_pull(out, args)
            return EXIT_OK
        raise RelayError(f"目标已存在且内容不同，拒绝覆盖：{final}", EXIT_CHECK)

    tmp_dir = dest / STAGING_DIRNAME / f".pull-{ptr['id']}-{os.getpid()}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        try:
            backend = _load_openi_backend(dry_run=False, chunk_size=chunk_size)
            if ptr.get("kind") == "model":
                res = backend.download_model(
                    ref, str(tmp_dir), expected_sha256=ptr["sha256"],
                    expected_size=int(ptr["size"]))
            else:
                res = backend.download_dataset(
                    ref, str(tmp_dir), expected_sha256=ptr["sha256"],
                    expected_size=int(ptr["size"]))
        except Exception as exc:  # noqa: BLE001 - 下载/校验失败统一可诊断
            code = _error_exit_code(exc)
            msg = f"OpenI 下载失败：{exc}"
            if args.json:
                print(_dump_json({"ok": False, "schema": PULL_SCHEMA,
                                  "id": ptr["id"], "error": msg,
                                  "error_code": str(getattr(exc, "code", "error"))}
                                 ).rstrip("\n"))
            print(f"错误：{msg}", file=sys.stderr)
            return code
        got = Path(str(res.get("path") or ""))
        if not got.is_file():
            raise RelayError("OpenI 后端未返回下载文件", EXIT_TRANSFER)
        # 独立复核（不轻信后端）：sha256/size 必须与指针一致才落盘
        actual_sha = sha256_file(got, chunk_size=hash_block)
        actual_size = got.stat().st_size
        if actual_sha != ptr.get("sha256") or actual_size != ptr.get("size"):
            raise RelayError(
                f"校验失败：下载文件与指针不一致（期望 sha256="
                f"{str(ptr.get('sha256'))[:16]}… size={ptr.get('size')}，"
                f"实际 sha256={actual_sha[:16]}… size={actual_size}）",
                EXIT_CHECK)
        if final.exists():
            if (final.is_file() and final.stat().st_size == ptr.get("size")
                    and sha256_file(final, chunk_size=hash_block) == ptr.get("sha256")):
                out = {"ok": True, "schema": PULL_SCHEMA, "id": ptr["id"],
                       "already": True, "path": str(final),
                       "bytes": ptr["size"], "sha256": ptr["sha256"],
                       "verified": True, "remote_ref": ref, "backend": "openi",
                       "state": ptr.get("state"), "cache_hit": bool(
                           res.get("cache_hit"))}
            else:
                raise RelayError(f"目标已存在且内容不同，拒绝覆盖：{final}",
                                 EXIT_CHECK)
        else:
            os.replace(got, final)
            out = {"ok": True, "schema": PULL_SCHEMA, "id": ptr["id"],
                   "already": False, "path": str(final),
                   "bytes": ptr["size"], "sha256": ptr["sha256"],
                   "verified": True, "remote_ref": ref, "backend": "openi",
                   "state": ptr.get("state"),
                   "cache_hit": bool(res.get("cache_hit"))}
        _print_pull(out, args)
        return EXIT_OK
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 清理与缓存 GC：prune / gc（T-1636）
# --------------------------------------------------------------------------- #
def _read_json_file(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_git_repo_root(path: Path) -> bool:
    return (Path(path) / ".git").exists()


def _looks_like_coord_repo(path: Path) -> bool:
    p = Path(path)
    return (p / "tasks").is_dir() and (p / "artifacts").is_dir()


def cmd_prune(args) -> int:
    """标记过期/超龄指针为 expired（默认 dry-run；不删记录、不删远端）。"""
    root = args.root
    apply = bool(args.apply)
    if args.dry_run and apply:
        raise RelayError("--dry-run 与 --apply 只能给一个", EXIT_USAGE)
    expired_only = bool(args.expired)
    keep_days = args.keep_days
    if keep_days is not None and float(keep_days) <= 0:
        raise RelayError(f"--keep-days 必须为正数：{keep_days}", EXIT_USAGE)
    if not expired_only and keep_days is None:
        expired_only = True  # 缺省按过期规则
    now = datetime.now(timezone.utc)
    candidates, skipped = [], []
    checked = 0
    for p in iter_pointer_files(root):
        checked += 1
        data, errs = load_pointer_file(p)
        if errs or not isinstance(data, dict):
            skipped.append({"id": p.stem, "reason": "invalid_pointer"})
            continue
        aid = str(data.get("id") or p.stem)
        state = str(data.get("state") or "")
        if state == "expired":
            skipped.append({"id": aid, "reason": "already_expired"})
            continue
        reasons = []
        ea = _parse_iso(data.get("expires_at"))
        if expired_only and ea is not None and ea <= now:
            reasons.append("expired")
        ca = _parse_iso(data.get("created_at"))
        if keep_days is not None and ca is not None \
                and (now - ca).total_seconds() > float(keep_days) * 86400.0:
            reasons.append("older_than_keep_days")
        if not reasons:
            continue
        age_days = None if ca is None else round(
            (now - ca).total_seconds() / 86400.0, 2)
        candidates.append({
            "id": aid, "task": data.get("task"), "kind": data.get("kind"),
            "name": data.get("name"), "state": state,
            "expires_at": data.get("expires_at"),
            "created_at": data.get("created_at"), "age_days": age_days,
            "reasons": reasons, "path": str(p),
        })
    marked = []
    if apply:
        now_s = _now_iso()
        for c in candidates:
            data, errs = load_pointer_file(Path(c["path"]))
            if errs or not isinstance(data, dict):
                skipped.append({"id": c["id"], "reason": "invalid_pointer"})
                continue
            data["state"] = "expired"
            data["expired_at"] = now_s
            data["expire_reason"] = ",".join(c["reasons"])
            save_pointer(root, data)
            marked.append(c["id"])
    result = {
        "schema": PRUNE_SCHEMA, "ok": True,
        "mode": "apply" if apply else "dry-run",
        "checked": checked, "candidates": candidates,
        "marked": marked, "changed": len(marked), "skipped": skipped,
        "expired": expired_only, "keep_days": keep_days,
    }
    if args.json:
        print(_dump_json(result).rstrip("\n"))
    else:
        verb = "已标记" if apply else "将标记（dry-run）"
        print(f"prune（{result['mode']}）：检查 {checked} 个指针，命中 "
              f"{len(candidates)} 个，{verb} {len(marked)} 个")
        for c in candidates:
            tag = " -> expired" if c["id"] in marked else ""
            print(f"  {c['id']}  state={c['state']}  reasons={','.join(c['reasons'])}"
                  f"  age_days={c.get('age_days')}{tag}")
    return EXIT_OK


def _refs_from_pointers(root) -> set:
    """协调仓里所有有效指针引用的 sha256 集合。"""
    refs = set()
    for p in iter_pointer_files(root):
        data, errs = load_pointer_file(p)
        if not errs and isinstance(data, dict) and isinstance(data.get("sha256"), str):
            refs.add(data["sha256"])
    return refs


def _scan_staging_dir(staging: Path, max_age_days: float, now_ts: float):
    """扫描 .staging：只认带 hive.artifact.staging/v1 标记的 .meta.json/.part。"""
    candidates, kept, untracked = [], 0, []
    if not staging.is_dir():
        return candidates, kept, untracked
    handled = set()
    for meta_p in sorted(staging.glob("*.meta.json")):
        meta = _read_json_file(meta_p)
        if not isinstance(meta, dict) or meta.get("schema") != STAGING_SCHEMA:
            untracked.append(meta_p.name)
            continue
        key = meta_p.name[:-len(".meta.json")]
        part_p = staging / f"{key}.part"
        files = [meta_p] + ([part_p] if part_p.is_file() else [])
        for f in files:
            handled.add(f.name)
        mtime = max(f.stat().st_mtime for f in files)
        age_days = (now_ts - mtime) / 86400.0
        item = {
            "kind": "staging", "key": key,
            "paths": [f"{STAGING_DIRNAME}/{f.name}" for f in files],
            "bytes": sum(f.stat().st_size for f in files),
            "age_days": round(age_days, 2),
            "_abs": [str(f) for f in files],
        }
        if age_days > float(max_age_days):
            candidates.append(item)
        else:
            kept += 1
    for e in sorted(staging.iterdir()):
        if e.is_file() and e.name not in handled and e.name not in untracked:
            untracked.append(e.name)
    return candidates, kept, untracked


def _scan_cache_dir(cache_dir: Path, refs: set, rel_prefix: str = ""):
    """扫描 OpenI 下载缓存：只清无指针引用（sha256 不在 pointers）的条目。"""
    candidates, kept, untracked = [], 0, []
    if not cache_dir.is_dir():
        return candidates, kept, untracked
    handled = set()
    for meta_p in sorted(cache_dir.glob("*.meta.json")):
        meta = _read_json_file(meta_p)
        if not isinstance(meta, dict) or meta.get("schema") != OPENI_CACHE_SCHEMA:
            untracked.append(meta_p.name)
            continue
        key = meta_p.name[:-len(".meta.json")]
        bin_p = cache_dir / f"{key}.bin"
        files = [meta_p] + ([bin_p] if bin_p.is_file() else [])
        for f in files:
            handled.add(f.name)
        sha = str(meta.get("sha256") or "")
        item = {
            "kind": "cache", "key": key,
            "paths": [f"{rel_prefix}{f.name}" for f in files],
            "bytes": sum(f.stat().st_size for f in files),
            "sha256": sha, "remote_ref": meta.get("remote_ref"),
            "_abs": [str(f) for f in files],
        }
        if not sha or sha not in refs:
            item["reason"] = "unreferenced_by_pointers"
            candidates.append(item)
        else:
            kept += 1
    for e in sorted(cache_dir.iterdir()):
        if e.is_file() and e.name not in handled and e.name not in untracked:
            untracked.append(e.name)
    return candidates, kept, untracked


def cmd_gc(args) -> int:
    apply = bool(args.apply)
    if args.dry_run and apply:
        raise RelayError("--dry-run 与 --apply 只能给一个", EXIT_USAGE)
    raw_dir = str(args.dir or "").strip()
    if not raw_dir:
        raise RelayError("缺少 --dir DIR", EXIT_USAGE)
    d = Path(raw_dir).expanduser().resolve()
    if not d.is_dir():
        raise RelayError(f"--dir 不是已存在目录：{raw_dir}", EXIT_USAGE)
    if _is_git_repo_root(d):
        raise RelayError(f"拒绝清理仓库根目录（含 .git）：{d}", EXIT_USAGE)
    if _looks_like_coord_repo(d):
        raise RelayError(
            f"拒绝清理协调仓根目录（含 tasks/ 与 artifacts/）：{d}", EXIT_USAGE)
    max_age = args.max_age_days
    if float(max_age) < 0:
        raise RelayError(f"--max-age-days 不能为负：{max_age}", EXIT_USAGE)
    refs = _refs_from_pointers(args.root)
    now_ts = datetime.now(timezone.utc).timestamp()

    staging = d / STAGING_DIRNAME
    candidates, kept, untracked = _scan_staging_dir(
        staging, float(max_age), now_ts)
    untracked = [f"{STAGING_DIRNAME}/{n}" for n in untracked]
    # 缓存目录：DIR 本身是缓存（顶层有 *.meta.json）或 DIR/cache 子目录
    cache_dirs = []
    if any(f.is_file() for f in d.glob("*.meta.json")):
        cache_dirs.append((d, ""))
    elif (d / "cache").is_dir():
        cache_dirs.append((d / "cache", "cache/"))
    for cd, prefix in cache_dirs:
        c2, k2, u2 = _scan_cache_dir(cd, refs, prefix)
        candidates += c2
        kept += k2
        untracked += [f"{prefix}{n}" for n in u2]

    removed, freed = [], 0
    if apply:
        for c in candidates:
            for abs_path in c.get("_abs") or []:
                _unlink_quiet(abs_path)
            removed.append({"kind": c["kind"], "key": c["key"],
                            "paths": c["paths"], "bytes": c["bytes"]})
            freed += int(c["bytes"])
    public = [{k: v for k, v in c.items() if not k.startswith("_")}
              for c in candidates]
    result = {
        "schema": GC_SCHEMA, "ok": True,
        "mode": "apply" if apply else "dry-run",
        "dir": str(d), "max_age_days": float(max_age),
        "referenced_pointers": len(refs),
        "candidates": public, "removed": removed,
        "removed_count": len(removed),
        "freed_bytes": freed if apply else 0,
        "would_free_bytes": sum(int(c["bytes"]) for c in public),
        "kept": kept, "skipped_untracked": untracked,
    }
    if args.json:
        print(_dump_json(result).rstrip("\n"))
    else:
        verb = "已清理" if apply else "将清理（dry-run）"
        print(f"gc（{result['mode']}）：{d} 命中 {len(public)} 项，{verb} "
              f"{len(removed)} 项，保留 {kept} 项，未标记文件 "
              f"{len(untracked)} 个不动")
        for c in public:
            print(f"  [{c['kind']}] {c['key']}  {c.get('reason', 'stale')}"
                  f"  bytes={c['bytes']}  {', '.join(c['paths'])}")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# SCNet→OpenI 一键中转：relay <file> --to openi（T-1637）
# --------------------------------------------------------------------------- #
def _handoff_doc(ptr, *, backend_name, remote_ref, remote_name, api_base,
                 status, steps, staging_dir, dry_run, error=None,
                 failed_step=None) -> dict:
    aid = str(ptr.get("id") or "")
    doc = {
        "schema": HANDOFF_SCHEMA,
        "artifact_id": aid,
        "task": ptr.get("task"),
        "kind": ptr.get("kind"),
        "name": ptr.get("name"),
        "sha256": ptr.get("sha256"),
        "size": ptr.get("size"),
        "backend": backend_name,
        "remote_ref": remote_ref,
        "remote_name": remote_name,
        "download_cmd": (f"python scripts/artifact_relay.py pull {aid} "
                         f"--dest <DIR> --backend openi"),
        "openi_url_info": {
            "api_base": api_base,
            "kind": ptr.get("kind"),
            "remote_name": remote_name,
            "remote_ref": remote_ref,
        },
        "status": status,
        "steps": steps,
        "staging_dir": str(staging_dir),
        "dry_run": bool(dry_run),
    }
    if error:
        doc["error"] = str(error)
        doc["failed_step"] = failed_step
    return doc


def _relay_out(doc: dict, args) -> None:
    out_file = str(getattr(args, "out", "") or "").strip()
    if out_file:
        _atomic_write_text(Path(out_file).expanduser(), _dump_json(doc))
    if args.json:
        print(_dump_json(doc).rstrip("\n"))
        return
    print(f"relay [{doc['status']}] {doc['artifact_id']}：{doc['kind']}"
          f"「{doc['name']}」 sha256={str(doc.get('sha256'))[:16]}… "
          f"size={doc.get('size')}")
    for st in doc.get("steps") or []:
        print(f"  - {st.get('step')}: {'OK' if st.get('ok') else 'FAIL'} "
              f"{st.get('detail', '')}")
    if doc.get("remote_ref"):
        print(f"remote_ref: {doc['remote_ref']}")
        print(f"download_cmd: {doc['download_cmd']}")
    if doc.get("error"):
        print(f"错误：{doc['error']}", file=sys.stderr)


def cmd_relay(args) -> int:
    root = args.root
    task = str(args.task or "").strip()
    kind = str(args.kind or "").strip()
    name = str(args.name or "").strip()
    to_name = str(args.to or "").strip().lower()
    steps = []
    raw_staging = str(getattr(args, "staging", "") or "").strip()
    staging_dir = (Path(raw_staging).expanduser().resolve() if raw_staging
                   else Path(root).expanduser().resolve() / ".hive" / "staging")
    chunk_size = _chunk_size_arg(args.chunk_size)

    def _doc(ptr, **kw):
        return _handoff_doc(ptr, steps=steps, staging_dir=staging_dir,
                            dry_run=bool(args.dry_run), **kw)

    def _finish(doc, code):
        _relay_out(doc, args)
        return int(code)

    stub_id = make_artifact_id(task, kind, name) \
        if (task and name and kind in KINDS) else ""

    # ---- 0) 参数/输入校验（失败 exit 2）----
    try:
        if to_name != "openi":
            raise RelayError(f"relay 仅支持 --to openi：{args.to!r}", EXIT_USAGE)
        if kind not in ("dataset", "model"):
            raise RelayError(
                f"relay 的 --kind 仅支持 dataset|model：{kind!r}", EXIT_USAGE)
        if args.dataset_name and args.model_name:
            raise RelayError("--dataset-name 与 --model-name 只能给一个", EXIT_USAGE)
        if kind == "model" and args.dataset_name:
            raise RelayError("model 请用 --model-name（或省略用 --name）", EXIT_USAGE)
        if kind == "dataset" and args.model_name:
            raise RelayError("dataset 请用 --dataset-name（或省略用 --name）",
                             EXIT_USAGE)
        remote_name = str(
            (args.model_name if kind == "model" else args.dataset_name) or name
        ).strip()
        if not remote_name:
            raise RelayError("缺少 --name（或 --dataset-name/--model-name）",
                             EXIT_USAGE)
        src = _check_add_file(args.file)
    except RelayError as exc:
        steps.append({"step": "add", "ok": False, "detail": str(exc)})
        stub = {"id": stub_id, "task": task, "kind": kind, "name": name,
                "sha256": None, "size": None}
        return _finish(_doc(stub, backend_name="openi", remote_ref=None,
                            remote_name=None, api_base="", status="failed",
                            error=str(exc), failed_step="add"), exc.code)

    sha = sha256_file(src, chunk_size=min(HASH_CHUNK, chunk_size))
    size = src.stat().st_size
    aid = make_artifact_id(task, kind, name)

    # ---- dry-run：零副作用，只输出计划（不写指针/不落盘/不上传）----
    if args.dry_run:
        steps.append({"step": "add", "ok": True,
                      "detail": f"would register {aid}"})
        steps.append({"step": "stage", "ok": True,
                      "detail": f"would stage to {staging_dir} (chunk={chunk_size})"})
        steps.append({"step": "push", "ok": True,
                      "detail": f"would upload {kind} as {remote_name}"})
        steps.append({"step": "verify", "ok": True,
                      "detail": "would verify pointer + local file"})
        api_base = ""
        plan_ref = f"openi://{kind}/{remote_name}/{src.name}"
        try:
            backend = _load_openi_backend(dry_run=True, chunk_size=chunk_size)
            if kind == "model":
                plan_ref = backend.upload_model(str(src), remote_name, meta={})
            else:
                plan_ref = backend.upload_dataset(str(src), remote_name, meta={})
            api_base = str(getattr(getattr(backend, "cfg", None),
                                   "api_base", "") or "")
        except Exception:  # noqa: BLE001 - 计划阶段拿不到后端也给出预览 ref
            pass
        stub = {"id": aid, "task": task, "kind": kind, "name": name,
                "sha256": sha, "size": size}
        doc = _doc(stub, backend_name="openi", remote_ref=str(plan_ref),
                   remote_name=remote_name, api_base=api_base, status="dry_run")
        doc["plan"] = {"local_path": str(src), "staging_dir": str(staging_dir),
                       "chunk_size": chunk_size}
        return _finish(doc, EXIT_OK)

    # ---- 1) add：登记指针（同 id 同内容幂等）----
    add_args = argparse.Namespace(
        root=root, file=str(src), task=task, kind=kind, name=name,
        backend="local", note=str(args.note or ""),
        expire_days=args.expire_days, force=False)
    try:
        add_res = _do_add(add_args)
    except RelayError as exc:
        steps.append({"step": "add", "ok": False, "detail": str(exc)})
        stub = {"id": aid, "task": task, "kind": kind, "name": name,
                "sha256": sha, "size": size}
        return _finish(_doc(stub, backend_name="openi", remote_ref=None,
                            remote_name=None, api_base="", status="failed",
                            error=str(exc), failed_step="add"), exc.code)
    ptr = add_res["pointer"]
    ptr_id = str(ptr["id"])
    steps.append({"step": "add", "ok": True,
                  "detail": add_res["pointer_path"]
                  + ("（已存在幂等）" if add_res.get("existed") else "")})

    # ---- 2) stage：本地分片中转到 staging dir ----
    try:
        st = _stage_copy(
            key=ptr_id, source=src, dest_root=staging_dir,
            expected_sha=str(ptr["sha256"]), expected_size=int(ptr["size"]),
            chunk_size=chunk_size, resume=bool(args.resume),
            orig_name=src.name, schema=STAGE_SCHEMA)
        steps.append({"step": "stage", "ok": True,
                      "detail": f"{st['dest']}（{st['chunks']} 块，"
                                f"resumed_from={st['resumed_from']}）"})
    except RelayError as exc:
        steps.append({"step": "stage", "ok": False, "detail": str(exc)})
        return _finish(_doc(ptr, backend_name="openi", remote_ref=None,
                            remote_name=None, api_base="", status="failed",
                            error=str(exc), failed_step="stage"), exc.code)

    # ---- 3) push：上传 OpenI 并迁移指针 local→uploaded ----
    meta = {"artifact_id": ptr_id, "task": task, "kind": kind,
            "sha256": ptr["sha256"], "size": ptr["size"], "relay": True}
    backend = None
    try:
        backend = _load_openi_backend(dry_run=False, chunk_size=chunk_size)
        if kind == "model":
            ref = backend.upload_model(str(src), remote_name, meta=meta)
        else:
            ref = backend.upload_dataset(str(src), remote_name, meta=meta)
    except Exception as exc:  # noqa: BLE001 - 失败保留 local 状态与 staging 断点
        code = _error_exit_code(exc)
        msg = (f"OpenI 上传失败（指针保持 {ptr.get('state')}，staging 断点"
               f"保留）：{exc}")
        steps.append({"step": "push", "ok": False, "detail": msg})
        api_base = str(getattr(getattr(backend, "cfg", None),
                               "api_base", "") or "")
        return _finish(_doc(ptr, backend_name="openi",
                            remote_ref=ptr.get("remote_ref"),
                            remote_name=remote_name, api_base=api_base,
                            status="failed", error=msg, failed_step="push"),
                       code)
    api_base = str(getattr(getattr(backend, "cfg", None), "api_base", "") or "")
    ptr["backend"] = "openi"
    ptr["state"] = "uploaded"
    ptr["remote_ref"] = str(ref)
    ptr["remote_name"] = remote_name
    ptr["uploaded_at"] = _now_iso()
    save_pointer(root, ptr)
    steps.append({"step": "push", "ok": True, "detail": str(ref)})

    # ---- 4) verify：独立复核指针 schema + 本地文件 sha256/size ----
    pfile = pointer_path(root, ptr_id)
    vdata, verrs = load_pointer_file(pfile)
    if verrs or not isinstance(vdata, dict):
        item = {"id": ptr_id, "ok": False, "problems": verrs or ["指针不可读"]}
    else:
        item = verify_one(pfile, vdata)
        if item["ok"] and (vdata.get("state") != "uploaded"
                           or not vdata.get("remote_ref")):
            item["ok"] = False
            item["problems"].append("state 不是 uploaded 或缺少 remote_ref")
    if not item["ok"]:
        msg = "；".join(str(x) for x in (item.get("problems") or ["校验失败"]))
        steps.append({"step": "verify", "ok": False, "detail": msg})
        return _finish(_doc(ptr, backend_name="openi",
                            remote_ref=ptr.get("remote_ref"),
                            remote_name=remote_name, api_base=api_base,
                            status="failed", error=msg, failed_step="verify"),
                       EXIT_CHECK)
    steps.append({"step": "verify", "ok": True,
                  "detail": "schema + 本地文件 sha256/size 校验通过"})
    doc = _doc(ptr, backend_name="openi", remote_ref=str(ref),
               remote_name=remote_name, api_base=api_base, status="uploaded")
    return _finish(doc, EXIT_OK)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 子命令：audit —— 只读审计全部 artifact 指针（T-1646）
# --------------------------------------------------------------------------- #
def _audit_issue(issues: list, aid: str, code: str, detail: str,
                 severity: str = "error") -> None:
    issues.append({"artifact_id": aid, "code": code, "detail": detail,
                   "severity": severity})


def audit_artifacts(root) -> dict:
    """只读扫描 artifacts/*.json，汇总完整性/过期/远端状态问题。"""
    files = iter_pointer_files(root)
    issues: list = []
    by_state = {s: 0 for s in STATES}
    total = 0
    expired_ids = []
    local_missing = 0
    sha_mismatch = 0
    missing_remote_ref = 0
    invalid = 0
    now = datetime.now(timezone.utc)
    for p in files:
        aid = p.stem
        data, errs = load_pointer_file(p)
        if data is None:
            invalid += 1
            _audit_issue(issues, aid, "bad_json",
                         "；".join(errs) if errs else "指针文件无法解析", "error")
            continue
        if errs:
            invalid += 1
            _audit_issue(issues, aid, "invalid_pointer", "；".join(errs), "error")
            continue
        total += 1
        state = str(data.get("state") or "")
        if state in by_state:
            by_state[state] += 1
        else:
            by_state[state] = by_state.get(state, 0) + 1
        # 过期
        ea = _parse_iso(data.get("expires_at"))
        if ea is not None and ea <= now:
            expired_ids.append(aid)
            _audit_issue(issues, aid, "expired",
                         f"已过期：expires_at={data.get('expires_at')}", "warn")
        # 本地文件缺失 / sha / size 不匹配
        lp = Path(str(data.get("local_path") or ""))
        if not lp.is_file():
            local_missing += 1
            sev = "error" if state == "local" else "warn"
            _audit_issue(issues, aid, "local_file_missing",
                         f"本地文件不存在：{data.get('local_path')}（state={state}）",
                         sev)
        else:
            try:
                actual_size = lp.stat().st_size
                actual_sha = sha256_file(lp)
            except OSError as exc:
                sha_mismatch += 1
                _audit_issue(issues, aid, "local_file_unreadable",
                             f"本地文件读取失败：{exc}", "error")
            else:
                if actual_size != data.get("size"):
                    sha_mismatch += 1
                    _audit_issue(issues, aid, "size_mismatch",
                                 f"size 不一致：指针 {data.get('size')}，实际 {actual_size}",
                                 "error")
                if actual_sha != data.get("sha256"):
                    sha_mismatch += 1
                    _audit_issue(issues, aid, "sha_mismatch",
                                 f"sha256 不一致：指针 {str(data.get('sha256'))[:16]}…，"
                                 f"实际 {actual_sha[:16]}…", "error")
        # uploaded 指针缺 remote_ref
        rr = data.get("remote_ref")
        if state == "uploaded" and not (isinstance(rr, str) and rr.strip()):
            missing_remote_ref += 1
            _audit_issue(issues, aid, "missing_remote_ref",
                         "uploaded 指针缺少 remote_ref", "error")
    errors = sum(1 for i in issues if i["severity"] == "error")
    warnings = sum(1 for i in issues if i["severity"] == "warn")
    summary = {
        "total": total,
        "by_state": by_state,
        "expired": len(expired_ids),
        "expired_ids": expired_ids,
        "local_missing": local_missing,
        "sha_mismatch": sha_mismatch,
        "missing_remote_ref": missing_remote_ref,
        "invalid": invalid,
        "errors": errors,
        "warnings": warnings,
    }
    return {
        "schema": AUDIT_SCHEMA,
        "ok": errors == 0,
        "strict": False,
        "summary": summary,
        "issues": issues,
    }


def cmd_audit(args) -> int:
    res = audit_artifacts(args.root)
    strict = bool(getattr(args, "strict", False))
    res["strict"] = strict
    errors = res["summary"]["errors"]
    warnings = res["summary"]["warnings"]
    failed = errors > 0 or (strict and warnings > 0)
    res["ok"] = not failed
    if args.json:
        print(_dump_json(res).rstrip("\n"))
    else:
        sm = res["summary"]
        print(f"artifact 审计：共 {sm['total']} 个指针（按状态 {sm['by_state']}），"
              f"过期 {sm['expired']}，本地缺失 {sm['local_missing']}，"
              f"sha/size 不匹配 {sm['sha_mismatch']}，"
              f"uploaded 缺 remote_ref {sm['missing_remote_ref']}，"
              f"坏指针 {sm['invalid']}；error={sm['errors']} warn={sm['warnings']}")
        for i in res["issues"]:
            print(f"[{i['severity']}] {i['artifact_id']} {i['code']} {i['detail']}")
    return EXIT_OK if res["ok"] else EXIT_CHECK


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

    p_stage = sub.add_parser(
        "stage", help="本地分片中转：流式分块复制到 DIR/.staging，可断点续传")
    p_stage.add_argument("target", help="已登记 artifact id 或普通文件路径")
    p_stage.add_argument("--dest", required=True, help="中转目标目录 DIR")
    p_stage.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                         help=f"分块字节数（缺省 {DEFAULT_CHUNK_SIZE}）")
    p_stage.add_argument("--resume", action="store_true",
                         help="从 .staging/<id>.part 已写偏移继续")
    p_stage.add_argument("--json", action="store_true")
    p_stage.set_defaults(func=cmd_stage)

    p_fetch = sub.add_parser(
        "fetch", help="从登记的 local_path 校验后分片复制到 DIR（--backend local）")
    p_fetch.add_argument("id")
    p_fetch.add_argument("--dest", required=True, help="落盘目录 DIR")
    p_fetch.add_argument("--backend", default="local", choices=list(BACKENDS))
    p_fetch.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    p_fetch.add_argument("--json", action="store_true")
    p_fetch.set_defaults(func=cmd_fetch)

    p_push = sub.add_parser(
        "push", help="推送已登记 artifact 到 OpenI（状态 local→uploaded）")
    p_push.add_argument("id")
    p_push.add_argument("--backend", default="openi", choices=list(BACKENDS))
    p_push.add_argument("--dataset-name", default="",
                        help="数据集目标名/项目（缺省用指针 name）")
    p_push.add_argument("--model-name", default="",
                        help="模型目标名（缺省用指针 name）")
    p_push.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    p_push.add_argument("--dry-run", action="store_true",
                        help="只打印传输计划，不上传、不改指针")
    p_push.add_argument("--force", action="store_true",
                        help="已 uploaded 也强制重传")
    p_push.add_argument("--json", action="store_true")
    p_push.set_defaults(func=cmd_push)

    p_pull = sub.add_parser(
        "pull", help="从 OpenI 拉回 artifact，校验 sha256/size 后原子落盘")
    p_pull.add_argument("id")
    p_pull.add_argument("--dest", required=True, help="落盘目录 DIR")
    p_pull.add_argument("--backend", default="openi", choices=list(BACKENDS))
    p_pull.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    p_pull.add_argument("--json", action="store_true")
    p_pull.set_defaults(func=cmd_pull)

    p_prune = sub.add_parser(
        "prune", help="标记过期/超龄 artifact 指针为 expired（默认 dry-run）")
    p_prune.add_argument("--expired", action="store_true",
                         help="选择 expires_at 已到的指针（缺省规则）")
    p_prune.add_argument("--keep-days", type=float, default=None,
                         help="选择 created_at 早于 N 天前的指针")
    p_prune.add_argument("--dry-run", action="store_true",
                         help="只列候选不改指针（缺省）")
    p_prune.add_argument("--apply", action="store_true",
                         help="真把命中指针 state 标记为 expired")
    p_prune.add_argument("--json", action="store_true")
    p_prune.set_defaults(func=cmd_prune)

    p_gc = sub.add_parser(
        "gc", help="清理 DIR/.staging 超龄临时件与无指针引用的 OpenI 缓存")
    p_gc.add_argument("--dir", required=True, help="中转目录或缓存目录")
    p_gc.add_argument("--max-age-days", type=float,
                      default=DEFAULT_GC_MAX_AGE_DAYS)
    p_gc.add_argument("--dry-run", action="store_true")
    p_gc.add_argument("--apply", action="store_true")
    p_gc.add_argument("--json", action="store_true")
    p_gc.set_defaults(func=cmd_gc)

    p_relay = sub.add_parser(
        "relay", help="SCNet→OpenI 一键中转：add→stage→push→verify 输出交接 JSON")
    p_relay.add_argument("file", help="待中转的大文件路径")
    p_relay.add_argument("--task", required=True, help="任务号，如 T-1637")
    p_relay.add_argument("--kind", required=True,
                         help="dataset|model（bundle 不支持 relay，参数校验在 cmd_relay 内）")
    p_relay.add_argument("--name", required=True, help="可读名称")
    p_relay.add_argument("--to", required=True, help="目标后端（当前仅 openi）")
    p_relay.add_argument("--staging", default="",
                         help="本地中转目录（缺省 <root>/.hive/staging）")
    p_relay.add_argument("--note", default="")
    p_relay.add_argument("--expire-days", type=int, default=None)
    p_relay.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    p_relay.add_argument("--dataset-name", default="")
    p_relay.add_argument("--model-name", default="")
    p_relay.add_argument("--resume", action="store_true",
                         help="stage 阶段从已写偏移断点续传")
    p_relay.add_argument("--dry-run", action="store_true",
                         help="零副作用演练：不写指针/不落盘/不上传")
    p_relay.add_argument("--out", default="", help="把交接 JSON 写入文件")
    p_relay.add_argument("--json", action="store_true")
    p_relay.set_defaults(func=cmd_relay)

    p_audit = sub.add_parser(
        "audit", help="只读审计全部 artifact 指针（sha/过期/缺失/远端状态）")
    p_audit.add_argument("--strict", action="store_true",
                         help="warn（如过期）也判失败")
    p_audit.add_argument("--json", action="store_true")
    p_audit.set_defaults(func=cmd_audit)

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

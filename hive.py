#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hive —— 多机 AI Agent 协同开发的任务总线（git-as-queue）。

设计要点
--------
* 协调仓库（hive repo）只存三样东西：任务卡 tasks/、收件箱 inbox/、结果 results/。
* 领取 = 向协调仓库 push 一个独占分支 claim/<task>；push 被拒 = 被别人抢走。
  依赖 git 服务端的引用更新原子性，不需要额外的锁服务。
* 结果 = push 分支 res/<task>，内容是 results/<task>.json；不碰 main。
* 所有 worker 都是「拉取式」：只要能 git fetch/push，就能工作，不需要被 SSH 进来。
* 代码仓库（light / lightmem / lightharness …）各自独立，任务卡里写 repo 名字，
  worker 用自己的本地克隆 + 每任务一个 git worktree 干活。

子命令
------
  init        初始化协调仓库
  agent add   登记一台机器/一个 agent（能力、仓库路径、启动命令）
  task new    新建任务卡
  assign      把任务放进某个 agent 的收件箱
  work        worker 主循环（领取 → 干活 → 提交 → 写结果）
  status      看板
  close       标记任务完成
  claim       手工领取（调试用）
  gc          回收过期租约
  cluster     常驻集群：自动发现/注册/选主，实时同步进度与租约
  ports       端口规划：默认值/当前生效值/占用体检

只用 Python 标准库 + git，Windows / FreeBSD / Linux 同一份代码。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import signal
import stat
import statistics
import subprocess
import subprocess as _subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 版本号：MAJOR.MINOR.PATCH，**PATCH 固定两位**（0.16.00 / 0.16.01 …）。
# 集群升级要跨机器比较版本，字符串比较会在 "0.16.10" vs "0.16.9" 上出错，
# 所以统一解析成整数三元组再比（parse_version / compare_versions）。
VERSION = "0.17.01"
VERSION_RE = re.compile(r"^(\d+)\.(\d{1,2})\.(\d{1,2})$")
IDENT = ["-c", "user.name=hive-worker", "-c", "user.email=hive@localhost"]
DEFAULT_STATE = Path.home() / ".hive"

# --------------------------------------------------------------------------- #
# 项目命名空间（T-0603）：默认组零迁移，非默认项目进子目录 / 子分支。
#   default : tasks/T-xxxx.md / claim/T-xxxx / res/T-xxxx / status/T-xxxx
#   <slug>  : tasks/<slug>/T-xxxx.md / claim/<slug>/T-xxxx / ...
# 所有路径和分支拼接都必须经过这里的函数，不许再散落 f"tasks/{tid}.md"。
# --------------------------------------------------------------------------- #
DEFAULT_PROJECT = "default"
PROJECT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PROJECT_RULE = "项目名必须是 1~32 位小写字母/数字/连字符，以字母或数字开头（[a-z0-9][a-z0-9-]{0,31}），不含大写、中文、斜杠"


def check_project_slug(value) -> str:
    """校验并归一化项目名。缺省 = ``default``；非法值明确报错给出规则。"""
    # CLI 的 --project 是 append 型（list 可多值），new/move 只接受一个值。
    if isinstance(value, (list, tuple)):
        if len(value) > 1:
            raise HiveError("task new/move 的 --project 只能给一个项目名")
        value = value[0] if value else None
    project = DEFAULT_PROJECT if value is None or str(value).strip() == "" else str(value).strip()
    if not PROJECT_SLUG_RE.match(project):
        raise HiveError(f"非法项目名 {project!r}：{PROJECT_RULE}")
    return project


def project_of_dir(path, root=None) -> str:
    """从卡文件的父目录推项目名：tasks/<slug>/T-x.md → slug，其余 → default。"""
    p = Path(path)
    if p.parent.name and p.parent.name != "tasks" and PROJECT_SLUG_RE.match(p.parent.name):
        return p.parent.name
    return DEFAULT_PROJECT


def project_of(card) -> str:
    """卡所属项目（缺省 default，非法 slug 按 default 处理，doctor 会单独报错）。"""
    card = card or {}
    project = str(card.get("project") or "").strip()
    if PROJECT_SLUG_RE.match(project):
        return project
    p = card.get("_path")
    return project_of_dir(p) if p else DEFAULT_PROJECT


def series_row_fields(card) -> dict:
    """状态行里项目/系列相关的只读字段（T-0606）。

    default 项目、无系列的卡**一个键都不加** —— 老 `status --json` /
    `task list --json` 的行结构与输出逐字节不变；只有真的带了信息才出现。
    """
    card = card or {}
    out: dict = {}
    project = project_of(card)
    if project != DEFAULT_PROJECT:
        out["project"] = project
    if hive_series is not None:
        name = hive_series.series_of(card)
        if name:
            out["series"] = name
            out["series_role"] = hive_series.series_role_of(card)
    else:  # pragma: no cover - 残缺部署：没有聚合模块也照样能把字段透出来
        name = str(card.get("series") or "").strip()
        if name:
            out["series"] = name
            out["series_role"] = str(card.get("series_role") or "main")
    return out


def card_relpath(tid, project=DEFAULT_PROJECT) -> str:
    """任务卡相对协调仓的路径（正斜杠，供 git / Path 共用）。"""
    p = check_project_slug(project)
    return f"tasks/{tid}.md" if p == DEFAULT_PROJECT else f"tasks/{p}/{tid}.md"


def branch_ref(kind: str, tid, project=DEFAULT_PROJECT) -> str:
    """分支名（不带 refs/heads/）。kind ∈ claim / res / status / task。"""
    p = check_project_slug(project)
    if kind not in ("claim", "res", "status", "task"):
        raise HiveError(f"未知分支类型 {kind!r}（只支持 claim/res/status/task）")
    return f"{kind}/{tid}" if p == DEFAULT_PROJECT else f"{kind}/{p}/{tid}"


# -- T-0604：agent 绑项目 + 组内稀疏 fetch ----------------------------------- #

def normalize_projects(value, strict: bool = True) -> "list[str]":
    """归一化项目列表：接受 list / 逗号分隔字符串 / 混合，去重且保序。

    CLI 的 ``--projects light,stream-workbench`` 和 agent json 的
    ``"projects": ["default", "light"]`` 都走这里。缺省（None / 空）一律
    ``["default"]`` —— 没有 projects 字段的老 agent 行为必须与今天一致。
    """
    if value is None:
        return [DEFAULT_PROJECT]
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    out: list[str] = []
    for item in items:
        for raw in re.split(r"[,\s]+", str(item).strip()):
            if not raw:
                continue
            if not PROJECT_SLUG_RE.match(raw):
                if strict:
                    raise HiveError(f"非法项目名 {raw!r}：{PROJECT_RULE}")
                log(f"忽略 agent 配置里的非法项目名 {raw!r}：{PROJECT_RULE}")
                continue
            if raw not in out:
                out.append(raw)
    return out or [DEFAULT_PROJECT]


def agent_projects(cfg: dict | None, strict: bool = False) -> "list[str]":
    """agent 加入的项目。老配置没这个字段 ⇒ 只有 default（兼容性红线）。"""
    return normalize_projects((cfg or {}).get("projects"), strict=strict)


def fetch_all_requested() -> bool:
    """``HIVE_FETCH_ALL=1``：总控/看板/doctor/archive 一次拉全项目。"""
    return os.environ.get("HIVE_FETCH_ALL", "").strip().lower() in (
        "1", "true", "yes", "on")


def fetch_refspecs(projects=None, all_projects: bool = False) -> "list[str]":
    """按加入的项目生成 fetch refspec；全量模式仍是一条老的通配。

    default 用平坦 refspec（不写 ``/<p>/``），非默认项目用 ``/<p>/*``；
    没有 projects 上下文（总控/看板/单测直接调 Hive.fetch）时保持全量，
    避免让不绑项目的老调用方突然看不见别的组。
    """
    if all_projects or fetch_all_requested():
        return ["+refs/heads/*:refs/remotes/origin/*"]
    if projects is None:
        return ["+refs/heads/*:refs/remotes/origin/*"]
    specs = ["+refs/heads/main:refs/remotes/origin/main"]
    for project in normalize_projects(projects):
        for kind in ("claim", "res", "status"):
            if project == DEFAULT_PROJECT:
                specs.append(f"+refs/heads/{kind}/*:refs/remotes/origin/{kind}/*")
            else:
                specs.append(
                    f"+refs/heads/{kind}/{project}/*:refs/remotes/origin/{kind}/{project}/*")
    return specs


def project_gate(card: dict | None, cfg: dict | None) -> tuple[bool, str]:
    """领卡前的项目闸门。返回 ``(放行, 拒绝原因)``。

    拒绝文案必须说清「属于哪个项目、本机没加入」，不能只写「跳过」——
    人工 assign 了跨项目卡时，日志里要能直接看到原因。
    """
    project = project_of(card)
    allowed = agent_projects(cfg)
    if project in allowed:
        return True, ""
    return False, (f"该卡属于项目 {project}，本机未加入"
                   f"（本机项目：{', '.join(allowed)}）")


def _scope_stamp_path(directory, agent: str) -> Path:
    return Path(directory) / ".hive" / "fetch-scope" / f"{agent or 'default'}.json"


def last_scoped_fetch_of(directory, agent: str) -> str:
    """``agent show`` 用：上次成功的组内 fetch 时间（本机文件，不进 git）。"""
    try:
        raw = json.loads(_scope_stamp_path(directory, agent).read_text(encoding="utf-8"))
        return str(raw.get("at") or "")
    except (OSError, ValueError, TypeError):
        return ""


def iter_card_paths(root, tid) -> "list[Path]":
    """本地按 tid 找卡（默认目录优先，再按项目目录），用于没有 project 参数的旧入口。"""
    root = Path(root)
    out = [root / card_relpath(tid)]
    base = root / "tasks"
    if base.is_dir():
        for d in sorted(base.iterdir()):
            if d.is_dir() and PROJECT_SLUG_RE.match(d.name) and d.name != DEFAULT_PROJECT:
                p = d / f"{tid}.md"
                if p.exists():
                    out.append(p)
    return [p for p in out if p.exists()]


def iter_card_files(root) -> "list[Path]":
    """热卡全集：tasks/T-*.md + tasks/<project>/T-*.md，不递归 archive，不重复。

    默认组走原来的 `tasks/T-*.md`，一个字节都不变；项目子目录只认合法 slug，
    避免把 `tasks/archive/` 这类管理目录当成项目扫进来。
    """
    root = Path(root)
    base = root / "tasks"
    out = sorted(base.glob("T-*.md"))
    if base.is_dir():
        for d in sorted(base.iterdir()):
            if d.is_dir() and PROJECT_SLUG_RE.match(d.name) and d.name != DEFAULT_PROJECT:
                out.extend(sorted(d.glob("T-*.md")))
    return out


def next_task_id(root) -> str:
    """下一个可用任务号：与 :func:`iter_card_files` 同一口径（含项目子目录）。

    T-0656：`task new` / `draft` 过去只扫 `tasks/T-*.md` 顶层，看不到
    `tasks/<project>/` 里更大的号——两个项目并行建卡时就会发出已被占用的号。
    result store 用**全局任务号**作 key，一撞号就串结果（T-0654 实测）。

    这里取热卡全集的最大号 +1，再做一次唯一性兜底：`tasks/` 下任意层级
    （含 archive 与暂不合法的历史目录）已有同名卡就继续递增，绝不复用旧号。
    """
    root = Path(root)
    nums = []
    for p in iter_card_files(root):
        bits = p.stem.split("-")
        if len(bits) > 1 and bits[1].isdigit():
            nums.append(int(bits[1]))
    taken = {p.stem for p in (root / "tasks").rglob("T-*.md")}
    n = max(nums, default=0)
    while True:
        n += 1
        tid = f"T-{n:04d}"
        if tid not in taken:
            return tid


# 端口默认值的唯一来源是 hive_ports.py。缺这个模块（例如老协调仓只拷了
# hive.py）时退回内置默认，不能让所有命令都起不来。
try:
    from hive_ports import (
        DASHBOARD_PORT as _PORT_DASHBOARD,
        DASHBOARD_HOST as _HOST_DASHBOARD,
        DASHBOARD_HOST_ENV as _DASH_HOST_ENV,
        CLUSTER_HTTP_PORT as _PORT_CLUSTER,
        CLUSTER_HTTP_ENV as _CLUSTER_PORT_ENV,
        CLUSTER_DISCOVERY_PORT as _PORT_CLUSTER_DISCOVERY,
    )
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    _PORT_DASHBOARD = 8787
    _HOST_DASHBOARD = "0.0.0.0"
    _DASH_HOST_ENV = "HIVE_DASHBOARD_HOST"
    _PORT_CLUSTER = 8788
    _CLUSTER_PORT_ENV = "HIVE_CLUSTER_PORT"
    _PORT_CLUSTER_DISCOVERY = 8789

# 子进程「无窗」出口（T-0206）。Windows 上 console 子进程在父进程没有控制台时
# 会自建一个可见控制台——看板每 30 秒 `hive status --json` 就闪一次黑窗。
# 统一走 hive_compat.no_window_kwargs()；缺这个模块（残缺部署）时退回空 dict。
try:
    from hive_compat import no_window_kwargs
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    def no_window_kwargs() -> dict:
        return {}

# 本机代码仓路径解析（本机记忆 > 本机 agent > 协调仓 > 工作区扫描 > 主控记忆，
# 见 hive_repos.py 顶部）。残缺部署（只拷了 hive.py）时退回旧的
# 「host 匹配 + 路径存在」逻辑，保证命令仍能跑。
try:
    import hive_repos
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_repos = None  # type: ignore[assignment]

# 多远端 main 对齐（T-1649）：remotes status/sync。
try:
    import hive_remotes
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_remotes = None  # type: ignore[assignment]

# 自愈式自动更新（修陈旧锁 → 快进 → 需要时重启看板 → 装定时任务）。
# 同样是可选依赖：只拷了 hive.py 的部署仍能跑其它命令。
try:
    import hive_autoupdate as _autoupdate
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    _autoupdate = None  # type: ignore[assignment]

# 机器硬条件（T-0600）：`machine_requirements` 的语法解析、判定与人话展示。
# 同样是可选依赖：残缺部署里没有这个文件时，所有展示按「卡上没有该字段」处理，
# 命令照常能跑（拦截行为在 T-0601，本卡不碰 claim / dispatch / work）。
try:
    import hive_machine
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_machine = None  # type: ignore[assignment]

# 工作区身份与体检（T-1609）：.hive/workspace.json + 运行数据计数。可选依赖。
try:
    import hive_workspace
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_workspace = None  # type: ignore[assignment]

# 系列任务聚合（T-0606）：只读逻辑组，不参与调度。可选依赖，残缺部署里
# 没有这个文件时 `series` 字段仍能写盘/保留，只是 `hive series` 命令不可用。
try:
    import hive_series
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_series = None  # type: ignore[assignment]

# FDE 字段与 Discovery 签字口径（T-1377）：唯一真源，可选依赖。
try:
    import hive_fde
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_fde = None  # type: ignore[assignment]

# Discovery 生命周期查询与建档（T-1386）：`hive discovery list|show|new`，可选依赖。
try:
    import hive_discovery
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_discovery = None  # type: ignore[assignment]

# 签约台账（T-1418）：`hive contract list|show|new|status`，可选依赖。
try:
    import hive_contract
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_contract = None  # type: ignore[assignment]

# 多租户模型（T-1419）：`hive tenant list|show|new|check`，可选依赖。
try:
    import hive_tenant
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_tenant = None  # type: ignore[assignment]

# 一页 FDE 简报（T-1420）：`hive fde brief <组>`，可选依赖。
try:
    import hive_fde_risk
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_fde_risk = None  # type: ignore[assignment]
try:
    import hive_fde_checklist
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_fde_checklist = None  # type: ignore[assignment]
try:
    import hive_fde_export
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_fde_export = None  # type: ignore[assignment]
try:
    import hive_fde_bundle
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_fde_bundle = None  # type: ignore[assignment]
try:
    import hive_fde_brief
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_fde_brief = None  # type: ignore[assignment]
try:
    import hive_fde_risk
except ImportError:  # pragma: no cover
    hive_fde_risk = None  # type: ignore[assignment]
try:
    import hive_fde_checklist
except ImportError:  # pragma: no cover
    hive_fde_checklist = None  # type: ignore[assignment]

# 轻量计划解析与变更记录（T-1389）：`hive plan show|append-change`，可选依赖。
try:
    import hive_plan
except ImportError:  # pragma: no cover - 只在残缺部署上走到
    hive_plan = None  # type: ignore[assignment]

DEFAULT_MAX_PER_REPO = 1
# 一张卡最多被看门狗**自动**回收几次；超了就转 blocked 退出流水线，不再无限重派。
# 0 = 一次都不许自动重派（首次判死即 blocked）。人工显式 `hive retry` 不受此限。
DEFAULT_MAX_RETRIES = 3
# T-0220：同一张卡「派发出去没人领」累计到这个次数就转 blocked 等人工。
# 与 max_retries 分开记：retries 是「跑过但失败」，dispatch_miss 是「压根没人接」。
DISPATCH_MISS_BLOCK_AT = 2

# 第四种 agent 模式：派单—接单（accept）。
# 主控把卡派到 agent 名下，机器上的 AI 由定时任务唤起后自己 `hive accept` 接单；
# 不需要常驻 worker，也不需要 command / launch / dispatchable。
# 2026-11-07 现场：15 台全 manual、派出去的 9 张卡在 10 分钟内被 watchdog 回收，
# 而 Windows 定时任务每小时才醒一轮 —— 卡在 agent 醒来之前就被收走了。
AGENT_MODES = ("exec", "verify", "manual", "accept")
# accept 单的接单窗口（分钟）：要覆盖定时任务的唤醒周期（默认每小时一轮），
# 默认 180 给足三轮余量。窗口内 watchdog 不回收、不累计 dispatch_miss。
DEFAULT_ACCEPT_WINDOW_MINUTES = 180
ACCEPT_WINDOW_ENV = "HIVE_ACCEPT_WINDOW_MINUTES"

# 网络类 git 操作（fetch / push / clone / ls-remote）的默认超时（秒）。
# subprocess.run 不传 timeout 就是无限等：2026-10-25 Gitea 约 12 小时不可达，
# `hive land --apply` 就静默卡死在 fetch 上，只能靠杀进程才发现。
# 可用环境变量 HIVE_NET_TIMEOUT 覆盖；<= 0 表示不限制（保留手动逃生口）。
NET_TIMEOUT_S = 120.0
NET_TIMEOUT_ENV = "HIVE_NET_TIMEOUT"

# ---------------------------------------------------------------- 声誉影子（T-0890）
#
# 只做对照，不改真实排序：开 `HIVE_REP_SHADOW=1` 时，同一批候选再按声誉排一遍，
# 把「若按 rep 排会换谁」追加到 ~/.hive/rep-shadow.jsonl。默认关闭且**短路**——
# 关了就不读盘、不算分、不建对象，避免「先算了再丢掉」的假开销。
REP_SHADOW_ENV = "HIVE_REP_SHADOW"
REP_SHADOW_LOG_ENV = "HIVE_REP_SHADOW_LOG"
REP_SHADOW_SNAPSHOT_ENV = "HIVE_REP_SNAPSHOT"
REP_SHADOW_BUDGET_MS = 50.0      # 单卡额外耗时上限；超了就降采样
REP_SHADOW_SAMPLE_EVERY = 10     # 降级后每 N 次采 1 次


def rep_shadow_enabled() -> bool:
    raw = str(os.environ.get(REP_SHADOW_ENV, "") or "").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


def rep_shadow_log_path() -> Path:
    raw = os.environ.get(REP_SHADOW_LOG_ENV, "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".hive" / "rep-shadow.jsonl"


def rep_shadow_snapshot_path() -> Path:
    raw = os.environ.get(REP_SHADOW_SNAPSHOT_ENV, "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".hive" / "rep-snapshot.json"


def mask_agent(name: str) -> str:
    """沿用 hiveteam `public_projection` 的脱敏口径：blake2b-8 取前 6 位十六进制。

    写盘前就换掉，不靠事后过滤——日志一旦落盘就被备份走了。
    """
    text = str(name or "").strip()
    if not text:
        return ""
    return "agent-" + hashlib.blake2b(text.encode("utf-8"), digest_size=8).hexdigest()[:6]


def load_rep_scores(path: Path | None = None) -> dict:
    """读 hiveteam 侧的声誉快照（只读，不在 hive 里存第二份真源）。

    认两种形状：`{"agents": {"<name>": {"score": 12}}}`（rep_replay --details-out 的产物），
    以及更早的 `{"agents": {"<name>": 12}}`。读不到就是空表，影子会如实记 `no-snapshot`。
    """
    target = path or rep_shadow_snapshot_path()
    try:
        doc = json.loads(Path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    scores: dict = {}
    for name, row in (doc.get("agents") or {}).items():
        if isinstance(row, dict):
            try:
                scores[str(name)] = int(row.get("score") or row.get("reputation") or 0)
            except (TypeError, ValueError):
                scores[str(name)] = 0
        elif isinstance(row, (int, float)):
            scores[str(name)] = int(row)
    return scores


def rep_shadow_pick(cands, scores: dict, planned: dict) -> str | None:
    """按声誉排的「影子赢家」：分数高的先，同分再看负载、名字（与真实排序同口径）。"""
    if not cands:
        return None
    return sorted(cands, key=lambda n: (-scores.get(n, 0), planned.get(n, 0), n))[0]


class RepShadow:
    """派单里的对照记录器。它**只写日志**，返回值不回灌到真实选择。"""

    def __init__(self, scores: dict | None = None, path: Path | None = None,
                 budget_ms: float = REP_SHADOW_BUDGET_MS):
        self.scores = load_rep_scores() if scores is None else dict(scores)
        self.path = Path(path) if path else rep_shadow_log_path()
        self.budget_ms = budget_ms
        self.total = 0
        self.changed = 0
        self.sampled = 0
        self.degraded = False
        self._tick = 0

    def _append(self, row: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass  # 日志写不进去不能拖垮派单

    def note(self, tid: str, cands, real: str, planned: dict) -> dict:
        self.total += 1
        self._tick += 1
        if self.degraded and self._tick % REP_SHADOW_SAMPLE_EVERY != 0:
            return {"sampled": False, "changed": False}
        started = time.perf_counter()
        shadow = rep_shadow_pick(cands, self.scores, planned)
        cost_ms = (time.perf_counter() - started) * 1000.0
        changed = bool(shadow and shadow != real)
        reason = "no-snapshot"
        if self.scores:
            reason = "score real=%d shadow=%d" % (
                self.scores.get(real, 0), self.scores.get(shadow or "", 0))
        self._append({
            "ts": iso(),
            "tid": tid,
            "real_pick": mask_agent(real),
            "shadow_pick": mask_agent(shadow) if shadow else "",
            "changed": changed,
            "reason": reason,
            "candidates": [{"agent": mask_agent(n), "score": self.scores.get(n, 0)} for n in cands],
        })
        self.sampled += 1
        if changed:
            self.changed += 1
        if cost_ms > self.budget_ms and not self.degraded:
            self.degraded = True
            self._append({
                "ts": iso(), "kind": "degraded",
                "cost_ms": round(cost_ms, 3),
                "reason": "单卡额外耗时超预算 %.0fms，改为每 %d 次采 1 次"
                          % (self.budget_ms, REP_SHADOW_SAMPLE_EVERY),
            })
        return {"sampled": True, "changed": changed, "cost_ms": round(cost_ms, 3)}

    def stats(self) -> dict:
        return {
            "enabled": True,
            "total": self.total,
            "sampled": self.sampled,
            "changed": self.changed,
            "changed_rate": round(self.changed / self.sampled, 4) if self.sampled else None,
            "degraded": self.degraded,
            "log": str(self.path),
        }

# claim 抢锁失败后的带抖动指数退避（T-0146）。
#
# 非快进拒绝仍是 claim 原子性的唯一来源（绝不加 --force）；这里只决定「失败之后」
# 是立刻放弃还是退一小步再试。参数集中在这里，环境变量可覆盖：
#   HIVE_CLAIM_BACKOFF_BASE    第一次退避的基数（秒，默认 0.5）
#   HIVE_CLAIM_BACKOFF_MAX     单次退避上限（秒，默认 8）
#   HIVE_CLAIM_BACKOFF_JITTER  抖动比例 0..1（默认 0.5，加在指数基数上）
#   HIVE_CLAIM_MAX_RETRIES     最多重试几次（默认 3；总 push 次数 = 1 + 这个数）
#
# 上限是「次数」而不是「时长」：每次 fetch/push 自身还有 HIVE_NET_TIMEOUT 兜底，
# 所以最坏总耗时也是有界的，不会出现无限退避。
CLAIM_BACKOFF_BASE_S = 0.5
CLAIM_BACKOFF_MAX_S = 8.0
CLAIM_BACKOFF_JITTER = 0.5
CLAIM_MAX_RETRIES = 3
CLAIM_BACKOFF_BASE_ENV = "HIVE_CLAIM_BACKOFF_BASE"
CLAIM_BACKOFF_MAX_ENV = "HIVE_CLAIM_BACKOFF_MAX"
CLAIM_BACKOFF_JITTER_ENV = "HIVE_CLAIM_BACKOFF_JITTER"
CLAIM_MAX_RETRIES_ENV = "HIVE_CLAIM_MAX_RETRIES"

# T-0216：status / sync-repos 的 fetch 前置比对（SHA + TTL）。
#
# 看板每 30s 跑一次 `hive status --json`，而 cmd_status 第一行就是 self.fetch() →
# git fetch --prune origin。远端一个字都没变也照样发网络请求。
#
# 做法：
#   1. remote_head(path)：`git ls-remote origin refs/heads/main refs/heads/master`，
#      超时 10s，GIT_TERMINAL_PROMPT=0，失败返回 ""。
#   2. fetch_if_changed(path, ttl=10)：先 remote_head()，与本地
#      refs/remotes/origin/main 比对；相同就不启动 fetch 子进程。
#      ls-remote 失败 → 回落无条件 fetch（网络抖动不能让跨机卡消失）。
#      10s 内重复调用只做一次 ls-remote（进程内按路径记 TTL）。
#
# 为什么不比 HEAD：本地落后但远端没动时，比 HEAD 会永远认为"需要 fetch"
# （HEAD 永远落后于 origin/main），导致每次都重 fetch —— 这正是要消除的浪费。
# 我们比的是「远端 main 的 SHA」和「本地缓存的 origin/main SHA」，跟本地 HEAD 无关。
FETCH_ALWAYS_ENV = "HIVE_FETCH_ALWAYS"
FETCH_IF_CHANGED_TTL_S = 10.0  # 进程内 ls-remote 结果缓存秒数

# T-0798：status 纯本地模式。看板每 20~60s fork 一次 `status --json`，
# cluster serve 的事件循环也在跑；两者叠加会在慢盘上产生持续的 git 网络
# 进程。开启后 status 全程不发起 ls-remote / fetch，三态判定只读本地
# 已有的 origin/* ref；远端新鲜度交给 T0/T1 事件与 T2 定时兜底。
# 默认关闭（函数返回 False），不设这个 env 的调用方行为逐字节不变。
STATUS_LOCAL_ONLY_ENV = "HIVE_STATUS_LOCAL_ONLY"


def status_local_only() -> bool:
    """当前进程是否请求 `status` 走纯本地（零网络探测）路径。"""
    return (os.environ.get(STATUS_LOCAL_ONLY_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on")

TASK_FIELDS = [
    "id", "title", "repo", "base", "state", "owner", "agent", "fresh",
    # T-0603：项目命名空间。缺省不写在卡面上；只在非默认项目写这一行，
    # 老卡的字节不变。位置放在 base 之后、state 之前，diff 好读。
    "project",
    # T-0606：系列任务。同系列 = 一个只读逻辑组，只用于聚合与收尾核验；
    # 不改变单卡状态机，删掉这两个字段卡的一切行为不变。缺省不写。
    "series", "series_role",
    "priority", "needs", "paths", "locks", "verify", "depends_on",
    "lease_minutes", "timeout_minutes", "created", "retries", "max_retries",
    # T-0188 追加到列表末尾（不动已有顺序）：避免所有旧卡被大面积重写。
    # 推送（dispatch-mark）与真正分派（assign）是两个动作，所以这是可选的派生字段。
    "dispatched_to", "dispatched_at",
    # accept 模式：AI 定时任务「接单」的时间（派单—接单的审计点）
    "accepted_at",
    # T-0206 追加：租约 fencing 序号。每次回收/重派 +1，结果里带上写入时的 fence，
    # land/close 用它识别「旧 worker 复活后写进来的过期结果」。
    "fence",
    # T-0220 追加：派发出去但一直没人领的次数。>=2 转 blocked 等人工，
    # 避免「派发→没人领→回收→再派发」的无限拉锯。
    "dispatch_miss",
    # T-0219 追加：冷热分离。`archived` 为真表示卡已移出热目录（tasks/archive/），
    # `archived_at` 记归档时刻。**必须列在这里**，否则 write_card 按 TASK_FIELDS
    # 遍历写盘时会把这两个字段直接丢掉——归档标记写不进去，列表就永远看不到它。
    "archived", "archived_at",
    # 搁置（shelved）：当前做不了、但不想删的卡。这三个字段把「什么时候、
    # 从什么状态、因为什么」钉在卡面上，日后翻出来才知道该放回还是废弃。
    "shelved_at", "shelved_from", "shelve_reason",
    # 出题人显式声明的复杂度档位（low/medium/high/xl）。不写则自动按
    # paths/verify/depends/needs/正文长度估算，见 task_budget()。
    "complexity",
    # 判据需要的运行环境（如 torch / avx2 / posix）。派单时用来避开「显式声明
    # 不具备该能力」的机器，防止判据在收集阶段假红（T-0342 / T-0344）。
    # 不写就完全不影响既有派单行为，属 opt-in。
    "verify_requires",
    # 机器硬条件（T-0600）：结果物只在哪台机器上、需要什么 OS / GPU / 磁盘。
    # 列表形态，复用 parse_card_text 既有的 `key:` + `  - item` 分支，不新增
    # 嵌套映射解析；解析与判定在 hive_machine.py，本卡只落字段与展示。
    "machine_requirements",
    # 本机产物卡（T-0602）：`manual: true` 表示「需人工 / 指定 agent 接单」，
    # 不参与普通自动派单竞争。只是建议值，出题人可以用 --no-manual 关掉。
    # 缺省不写这一行，老卡字节不变。
    "manual",
]

# --------------------------------------------------------------------------- #
# 任务时间预算（2026-11-11）：按复杂度给时间，别再一刀切
#
# 现场：近期多张卡给的窗口只有十来分钟，任务还在跑就被 watchdog / 看板判成
# 异常。一刀切的固定 timeout 对「改 1 个文档」和「改 40 个文件 + 全量回归」
# 显然不该是同一个数；租约还要覆盖「派单等待 + 执行 + 验收 + 写结果」，
# 比纯执行超时长得多。
# --------------------------------------------------------------------------- #

# 值 = 该档位的分数下限（显式声明时把自动评分抬到这个下限）。
COMPLEXITY_LEVELS = {"low": 0, "medium": 3, "high": 7, "xl": 18}
# 系列角色（T-0606）：只影响收尾核验口径，不影响领取。
SERIES_ROLE_CHOICES = ["main", "verify", "docs", "followup"]
# 有进度上报的卡视为「还在跑」的宽限期（分钟）：心跳晚一点不该立刻判异常。
STALE_GRACE_MINUTES = 15
# manual 这类靠人/定时任务来接单的 agent，10 分钟派单窗口太短。
DEFAULT_MANUAL_OFFER_MINUTES = 60


def task_complexity(card: dict, body: str = "") -> int:
    """按卡面可观测信号估一个复杂度分。分数只用于分档，不是精确耗时预测。"""
    score = 2 * len(card.get("paths") or [])
    score += 3 * len(card.get("verify") or [])
    score += 3 * len(card.get("depends_on") or [])
    needs = [str(n).lower() for n in (card.get("needs") or [])]
    if "code" in needs:
        score += 3
    if "verify" in needs:
        score += 2
    if "docs" in needs:
        score += 1
    n = len(body or "")
    if n >= 4000:
        score += 4
    elif n >= 2000:
        score += 3
    elif n >= 1000:
        score += 2
    elif n >= 400:
        score += 1
    if str(card.get("priority") or "").upper() == "P0":
        score += 1
    level = str(card.get("complexity") or "").strip().lower()
    if level in COMPLEXITY_LEVELS:
        score = max(score, COMPLEXITY_LEVELS[level])
    return score


def task_budget(card: dict, body: str = "") -> dict:
    """返回 {'score','level','timeout_minutes','lease_minutes','note'}。

    分档刻意保守：宁可给宽裕，也不要让还在执行的任务被判异常。
    lease 至少是 timeout 的 1.5 倍再留 30 分钟缓冲，因为租约覆盖的是
    整条交付链路而不是单次命令。
    """
    score = task_complexity(card, body)
    if score <= 2:
        timeout, lease, level = 60, 180, "low"
    elif score <= 6:
        timeout, lease, level = 90, 180, "medium"
    elif score <= 11:
        timeout, lease, level = 120, 240, "high"
    elif score <= 17:
        timeout, lease, level = 180, 300, "high"
    else:
        timeout, lease, level = 240, 360, "xl"
    lease = max(lease, int(timeout * 1.5) + 30)
    return {
        "score": score, "level": level,
        "timeout_minutes": timeout, "lease_minutes": lease,
        "note": (f"复杂度 {score} 分（{level}）：paths={len(card.get('paths') or [])}、"
                 f"verify={len(card.get('verify') or [])}、"
                 f"depends={len(card.get('depends_on') or [])}、正文={len(body or '')} 字"),
    }

# 文件级锁（任务卡 `locks` 字段）的判定在 conflict.py。放 try 里是因为 hive.py 允许被
# 单独拷进协调仓（`init` 只拷 hive.py）：缺模块时不该连 `status` 都起不来，
# 只有真用到 `locks` 才报错（见 Hive._paths_conflict）。
try:
    import conflict
except ImportError:  # pragma: no cover - 只在缺 conflict.py 的残缺部署上走到
    conflict = None

# 派发流水线三件套（T-0184 / T-0185 / T-0186）：本卡负责把它们接进 CLI 与 MCP。
# 同样放 try 里：`init` 只拷 hive.py 的残缺部署不该因为缺这些纯逻辑模块就起不来，
# 只有真用到 prompt / dispatch-mark / status 的派发阶段才报错。
try:
    import dispatch_prompt as dp
    import dispatch_tracking as dt
    import pending_matcher as pm
except ImportError:  # pragma: no cover - 只在缺模块的残缺部署上走到
    dp = dt = pm = None

PROMPT_HEADER = """\
你是「蜂巢（Hive）」的一名任务执行者。你只负责下面这一张任务卡，不要越界。

## 硬性规则

1. 工作目录就是为你单独创建的 git worktree，分支 `task/{tid}`；不要 cd 到别的目录。
2. 只修改任务卡 `paths` 允许的路径；需要改其它文件时，停下来在 `.hive/summary.md` 里说明原因。
3. 不要 `git push`，不要切分支，不要动 `main`。提交由 worker 统一完成（你也可以自行小步 commit）。
4. 完成后必须写 `.hive/summary.md`（中文，5–15 行）：做了什么、改了哪些文件、跑了什么验证、遗留什么风险。
5. 如果做不完，也要写 `.hive/summary.md`，把卡住的原因和下一步写清楚，不要沉默退出。

## 任务卡
"""


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #

def now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def lease_until_iso(value) -> str:
    """把「租约截止时间」统一成带时区的 ISO 串。

    store 的 `claims.lease_until` 是 REAL（epoch 秒），Git 的 claims/<tid>.json
    是 ISO 串；下游 submit / status / doctor 一律 `parse_iso(x) < now()`，
    必须先收敛成同一种类型，否则 float 直接进 iso() 就是 AttributeError
    （`hive status` 崩、T-0246 的 submit 也崩在同一处）。
    None / 空串 / 0（没有租约）一律返回空串。
    """
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value
    try:
        epoch = float(value)
    except (TypeError, ValueError):
        return ""
    if epoch <= 0:
        return ""
    try:
        return iso(datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone())
    except (OverflowError, OSError, ValueError):
        return ""


def _int_or_zero(v) -> int:
    """把卡面字段宽松转成非负整数（缺省 / 脏数据一律当 0）。"""
    if v is None or v == "":
        return 0
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def log(msg: str) -> None:
    print(f"[hive {now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# 剪贴板：`hive prompt --clip` 用（增强，不是契约 —— 失败只警告不改退出码）
# --------------------------------------------------------------------------- #

def _copy_clipboard(text: str) -> bool:
    """把 text 复制到系统剪贴板。**没有任何工具可用**时返回 False（并打警告）。

    Windows 用 `clip`（复用 Worker 手动模式里的写法，`shell=True, text=True`）；
    其它平台依次尝试 `pbcopy` / `xclip -selection clipboard` / `wl-copy`。
    工具存在但写入失败不抛异常、也不改变退出码 —— 剪贴板只是便利，不是派发指令本身。
    """
    candidates: list[list[str]]
    if os.name == "nt":
        candidates = [["clip"]]
    else:
        candidates = [["pbcopy"], ["xclip", "-selection", "clipboard"],
                      ["wl-copy"]]
    for cmd in candidates:
        try:
            subprocess.run(cmd, input=text, text=True, shell=(os.name == "nt"),
                           check=False, capture_output=True, timeout=10,
                           **no_window_kwargs())
        except (OSError, subprocess.SubprocessError):
            # 工具不存在或超时：换下一个
            continue
        return True
    log("警告：没有可用的剪贴板工具（clip/pbcopy/xclip/wl-copy），已跳过复制")
    return False


def current_host() -> str:
    """当前机器名（小写）。多机协作时用它区分 agent 归属哪台机器。"""
    for name in (os.uname().nodename if hasattr(os, "uname") else "",
                 os.environ.get("COMPUTERNAME", ""),
                 os.environ.get("HOSTNAME", "")):
        if name:
            return str(name).strip().lower()
    return ""


def agent_host(cfg: dict) -> str:
    """agent 配置里声明的机器名（小写）；没写返回空串。"""
    return str((cfg or {}).get("host") or "").strip().lower()


class HiveError(Exception):
    pass


ENV_WORKTREES = "HIVE_WORKTREES"


# -- 卡面「簿记」字段（T-0702） ---------------------------------------------- #
# hive 自己会写的控制字段：丢了能从 origin / store 重建，不算人的语义改动。
# 反面（必须当语义改动拦住）：title / paths / verify / depends_on / body / priority /
# repo / base / series / 任何列表项与正文。
BOOKKEEPING_CARD_FIELDS = frozenset({
    "state", "owner", "agent", "retries", "fence",
    "lease", "lease_until", "lease_minutes", "lease_owner", "claimed_at",
    "updated", "updated_at", "last_sync", "last_dispatch", "dispatch_at",
    "closed_at", "finished_at", "result",
})

_CARD_FIELD_LINE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):")
_CARD_PATH_RE = re.compile(r"^tasks/[a-z0-9-]+/T-\d+\.md$")


def card_bookkeeping_diff(dir, path, base: str = "origin/main") -> tuple[bool, set[str]]:
    """一张脏卡相对 ``base`` 的改动是否「纯簿记」。返回 (是纯簿记, 变了的字段)。

    判定口径保守：**每一行**变动都必须是 `key: value` 形式的字段行，且 key 在
    :data:`BOOKKEEPING_CARD_FIELDS` 里。只要出现正文、列表项（`- verify`）、缩进
    续行、空行增删，就按语义改动处理 —— 宁可让人来看，也不替人丢东西。
    """
    diff = git(["diff", "-U0", base, "--", path], dir, check=False)
    if diff.returncode != 0:
        return False, set()
    fields: set[str] = set()
    for line in (diff.stdout or "").splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if not line or line[0] not in "+-":
            continue
        body = line[1:].strip()
        if not body:          # 加了/删了空行，多半动了结构
            return False, fields
        m = _CARD_FIELD_LINE.match(body)
        if not m or m.group(1) not in BOOKKEEPING_CARD_FIELDS:
            return False, fields
        fields.add(m.group(1))
    return (True, fields) if fields else (False, set())


def classify_bookkeeping_dirty(dir, dirty: str) -> tuple[bool, dict[str, set[str]]]:
    """把 ``git status --porcelain`` 的输出分类成「纯簿记」与否。

    返回 ``(可丢弃, {卡相对路径: 变动字段})``。任何一条不满足——不是卡文件、
    状态是新增/删除/改名/冲突、diff 里出现语义字段——都返回 ``(False, ...)``，
    调用方据此保留原来的「拒绝并让人处理」行为。
    """
    touched: dict[str, set[str]] = {}
    for raw in dirty.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        # porcelain 本形是 "XY path"（第 3 列固定一个空格）。调用方若是先
        # 整体 .strip() 过（首行的第一位空格会被吃掉），这里要能认出来，
        # 否则 Windows 现场会把一条合法簿记误判成语义改动。
        if len(line) >= 3 and line[2] == " ":
            status, path = line[:2], line[3:].strip()
        elif len(line) >= 2 and line[1] == " ":
            status, path = line[0], line[2:].strip()
        else:
            return False, {}
        if "M" not in status or any(c in status for c in "ADRCU?"):
            return False, {}
        if not _CARD_PATH_RE.match(path):
            return False, {}
        pure, fields = card_bookkeeping_diff(dir, path)
        if not pure:
            return False, {}
        touched[path] = fields
    return (True, touched) if touched else (False, {})


def worktree_root(agent_name: str, cfg: dict | None = None,
                  state_root: str | Path | None = None) -> Path:
    """本机 worktree 根目录（claim / take / submit 必须共用这一套推导）。

    多机协作时 ``agents/<name>.json`` 是全集群共享的：里面 ``worktrees`` 写的
    是**登记那台机器**的绝对路径（如 ``G:/dswork/.../.worktrees/scnet-win``）。
    另一台机器拿它当自己的 worktree 根，就会出现「claim 在 A 处建、submit 去
    B 处找」或「worktree 不存在: 别的机器的盘符」——T-0575 现场。

    优先级：
      1. ``HIVE_WORKTREES`` —— 本机当场指定，最高优先；
      1.5 **当前目录就在某棵 worktree 里**（``…/worktrees/<agent>/<T-xxxx>``）
          → 取它的上一级。人在树里跑 ``submit`` 时这是最可靠的"本机"证据，
          比共享 agent 登记强（T-0575：登记里是别的机器的盘符）；
      2. agent 登记的 ``worktrees`` —— 只有在本机可用（目录或父目录存在）才用；
      3. ``HIVE_STATE/agents/<agent>/wt``（或默认 ``~/.hive/...``）兜底。

    仓库路径同理走 :meth:`Hive.code_repo`（env > 本机记忆 > agent 登记 > 扫描），
    本函数只管 worktree 根。两者都不再从共享配置里硬读别的机器的路径。
    """
    env = (os.environ.get(ENV_WORKTREES) or "").strip()
    if env:
        return Path(env).expanduser()
    here = worktree_root_from_cwd()
    if here is not None:
        return here
    configured = str((cfg or {}).get("worktrees") or "").strip()
    if configured:
        p = Path(configured).expanduser()
        # 登记路径在本机不存在（父目录也没有）说明它属于别的机器，不能拿来用。
        if p.exists() or p.parent.exists():
            return p
    root = (Path(state_root).expanduser() if state_root else
            Path(os.environ.get("HIVE_STATE")
                 or DEFAULT_STATE / "agents" / agent_name).expanduser())
    return root / "wt"


TASK_DIR_RE = re.compile(r"^T-\d{3,6}$")
WORKTREE_DIR_NAMES = ("worktrees", ".worktrees")


def worktree_root_from_cwd(start: Path | None = None) -> Path | None:
    """从当前目录往上找到「…/<worktrees>/<agent>/<T-xxxx>」并返回 agent 那一级。

    布局实际是 ``<仓库>/.worktrees/<agent>/<T-xxxx>``：目录名像任务号、且**它的
    某个祖先**叫 ``worktrees``（或 ``.worktrees``）时，根就是夹在中间的那一层
    （``…/.worktrees/<agent>``）。找不到就返回 None，退回旧逻辑 —— 宁可推不出来，
    也不要把一个随便的 T-xxxx 目录当成 worktree 根。
    """
    try:
        cur = Path(start or Path.cwd()).expanduser().resolve()
    except OSError:
        return None
    chain = [cur, *cur.parents]
    for i, cand in enumerate(chain):
        if not TASK_DIR_RE.match(cand.name):
            continue
        for j in range(i + 2, len(chain)):
            # 祖辈里必须有一层就叫 worktrees / .worktrees（真实布局），
            # 不能靠"名字里含 worktree"——目录名里偶然带这个词的地方太多。
            if chain[j].name.lower() in WORKTREE_DIR_NAMES:
                return chain[j - 1] if j - 1 >= 0 else None
    return None


def worktree_missing_hint(tid: str, wt, repo) -> str:
    """`worktree 不存在` 的可操作提示（T-0575 / T-0707）。"""
    return (f"worktree 不存在: {wt}\n"
            f"本机解析的仓库路径: {repo}\n"
            f"常见原因与修复：\n"
            f"  1) 没在本机领过这张卡：`hive take {tid} --agent <name>`（或 claim）重新建树；\n"
            f"  2) 已设 HIVE_WORKTREES 但指到别处：`echo $env:HIVE_WORKTREES` 核对，"
            f"或 cd 进 {tid} 的 worktree 目录再 submit（现在会按当前目录推导根）；\n"
            f"  3) 共享 agent 登记里是别的机器的盘符：本机用 `hive agent add ... "
            f"--worktrees <本机路径>` 覆盖，或临时 `HIVE_WORKTREES=<本机根>`。")


def _rmtree_onerror(func, path, _exc_info):  # pragma: no cover - 只在真出错时回调
    """`shutil.rmtree(onerror=...)` 回调：去掉只读位再删（Windows 常见）。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def remove_worktree_dir(repo, wt) -> dict:
    """删一个 worktree，并保证目录不残留（T-0704）。

    旧写法是 `git worktree remove --force` 再 `shutil.rmtree(wt, ignore_errors=True)`：
    Windows 上 git 已经把文件和 .git 元数据清干净了，但 rmtree 删目录那一步会被
    句柄（或「当前目录在树里」）挡住，而 ignore_errors 把失败吞掉 —— 结果留下一个
    空目录。下一次 `git worktree add` 会因为「路径已存在」直接失败，人得先手删目录
    + `git worktree prune`（T-0674 现场）。

    口径（三条都要满足）：
      * 不存在 / 空目录 → 删掉，返回 cleaned=True（空目录就是残留物）；
      * 非空且没有 .git → **不删**，返回 cleaned=False + 文件清单（可能是别人的目录）；
      * 有 .git → 先当活 worktree 删，删不掉再报残留（带可操作提示）。
    """
    wt = Path(wt)
    out: dict = {"path": str(wt), "cleaned": True, "leftover": [], "message": ""}
    if not wt.exists():
        out["message"] = "目录不存在"
        return out

    has_git = (wt / ".git").exists()
    entries = sorted(p.name for p in wt.iterdir())
    if entries and not has_git:
        out.update(cleaned=False, leftover=entries[:8],
                   message=(f"{wt} 不是 git worktree 且非空（{len(entries)} 项），"
                            "不删：" + ", ".join(entries[:8])))
        log(f"⚠ {out['message']}")
        return out

    if has_git:
        git(["worktree", "remove", "--force", str(wt)], repo, check=False)
    git(["worktree", "prune"], repo, check=False)

    if wt.exists():
        kwargs = ({"onexc": _rmtree_onerror} if sys.version_info >= (3, 12)
                  else {"onerror": _rmtree_onerror})
        try:
            shutil.rmtree(wt, **kwargs)
        except TypeError:  # 解释器两边都挑嘴时退到旧签名
            shutil.rmtree(wt, onerror=_rmtree_onerror)
        except OSError:
            pass

    if wt.exists():
        try:
            if not any(wt.iterdir()):
                os.rmdir(wt)   # Windows：rmtree 删空目录会失败，rmdir 通常能过
        except OSError:
            pass

    if wt.exists():
        leftover = sorted(str(p.relative_to(wt)) for p in list(wt.rglob("*"))[:8])
        out.update(cleaned=False, leftover=leftover,
                   message=(f"worktree 删不掉，仍残留：{', '.join(leftover) or '（空目录被占用）'}；"
                            "多半是有进程/终端把当前目录放在这棵树里，退出后再删"))
        log(f"⚠ {out['message']}")
    else:
        out["message"] = "已删除"
    return out


def local_repo_path(h: "Hive", repo_name: str, cfg: dict | None = None) -> Path:
    """给 claim/submit 用的「本机仓库路径」（不要再直读共享 agent 配置）。

    优先级与 ``hive repo`` 一致：环境变量 > 本机记忆 > 本机 agent 登记 >
    工作区扫描 > 主控记忆。即使没有任何 agent 声明这个仓名（例如刚接手的机器），
    环境变量 / 本机记忆也必须能把它解析出来——这正是多机场景的常见形态。

    最后兜底：agent 配置里那条路径在本机确实是 git 仓（老部署 / 未写 host 的
    测试夹具）才用，绝不再拿别的机器的路径去 git 操作。
    """
    configured = str(((cfg or {}).get("repos") or {}).get(repo_name) or "").strip()

    # 1) 环境变量 HIVE_REPO_<NAME> —— 显式指定，最高优先
    if hive_repos is not None:
        env_path = hive_repos.env_override(repo_name)
        if env_path:
            p = Path(env_path).expanduser()
            if hive_repos.is_git_repo(p):
                return p
        # 2) 本机记忆 ~/.hive/repo-bindings.json（按 host 分桶）
        entry = hive_repos.BindingStore(host=current_host()).get(repo_name)
        if entry and entry.get("path"):
            p = Path(str(entry["path"])).expanduser()
            if hive_repos.is_git_repo(p):
                return p

    # 3) 共享配置里的路径在本机**确实是 git 仓**就用它。这一步必须排在
    #    code_repo() 的完整扫描之前：submit 是高频路径，旧代码就是直接读这里，
    #    先跑一遍工作区扫描会让同步段凭空多出十几秒（T-0492 的 15s 预算）。
    if configured:
        p = Path(configured).expanduser()
        if hive_repos is not None and hive_repos.is_git_repo(p):
            return p
        if (p / ".git").is_dir() or (p / ".git").is_file():
            return p

    # 4) 配置里的路径在本机不存在（多半是别的机器的盘符）：才做完整本机解析
    #    （本机 agent 登记 / 工作区扫描 / 主控记忆），慢一点可以接受。
    try:
        return h.code_repo(repo_name)
    except HiveError:
        pass
    raise HiveError(
        f"本机找不到代码仓 {repo_name!r} 的可用路径；"
        f"用 HIVE_REPO_{re.sub(r'[^A-Za-z0-9]', '_', repo_name).upper()} "
        f"或 hive repo bind {repo_name} <path> 指定本机路径")


class StoreCallError(HiveError):
    """store 调用失败，带机器可读的分类。

    以前所有失败都被压成一句 HiveError 字符串，Worker.claim 再把字符串丢掉，
    上层只能一律翻译成「已被别人领取，抢不到」——leader 明明是「没有这张卡」，
    也会报成被抢。kind 让调用方能说人话：

        no_task       leader store 没摄入这张卡（新卡）
        taken         确实被别的 agent 领走了
        unavailable   集群/store 不可用、无主、未达多数
        unsupported   对端是旧版节点，不认识这个动作（要兼容回退）
        machine       卡面机器硬条件与本机不符（T-0601；**不是**被别人抢走，
                      也不是卡有问题 —— 换一台合格的机器照常能领）
        other         其它业务错误（已关闭、已有结果…）
    """

    def __init__(self, message: str, kind: str = "other", code: str = "",
                 http: int | None = None, reasons: list[str] | None = None):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.http = http
        # 机器条件不符时逐条原因（MCP / skip 记录 / 看板都要能归因）
        self.reasons = list(reasons or [])

    def describe(self, tid: str) -> str:
        if self.kind == "no_task":
            return (f"{tid} 领取失败：leader store 里没有这张卡（新卡未摄入）。"
                    f"已尝试自动补登记；如仍失败，可在 leader 上重跑摄入。"
                    f"原始错误：{self}")
        if self.kind == "taken":
            return f"{tid} 已被别人领取：{self}"
        if self.kind == "unavailable":
            return (f"{tid} 领取失败：store / 集群不可用（无主、未达多数或服务未启），"
                    f"不是被别人抢走。原始错误：{self}")
        if self.kind == "unsupported":
            return (f"{tid} 领取失败：对端节点版本较旧、不支持本次操作；"
                    f"已尝试兼容回退。原始错误：{self}")
        if self.kind == "deps":
            return (f"{tid} 领取失败：依赖未完成，不能开工。{self}；"
                    f"确需强领用 --force-deps（人工入口，自动循环不允许）。")
        if self.kind == "fde":
            return (f"{tid} 领取失败：{self}。Discovery 未签字，卡仍然 ready，"
                    f"不会派发 / 领取。")
        if self.kind == "machine":
            why = "；".join(self.reasons) if self.reasons else str(self)
            return (f"{tid} 领不了：这台机器不满足卡面的机器硬条件（{why}）。"
                    f"不是被别人抢走，也不是卡有问题 —— 卡仍然 ready，"
                    f"换一台合格的机器照常能领。")
        return f"{tid} 领取失败：{self}"


# --------------------------------------------------------------------------- #
# 版本号：X.Y.Z，PATCH 段固定两位
# --------------------------------------------------------------------------- #

def parse_version(text: str) -> tuple[int, int, int]:
    """把 "0.16.00" / "0.16.1" 解析成 (0, 16, 0) / (0, 16, 1)，用于数值比较。"""
    m = VERSION_RE.match(str(text or "").strip())
    if not m:
        raise HiveError(
            f"版本号格式非法：{text!r}；应为 MAJOR.MINOR.PATCH，"
            f"且修订段两位（例 0.16.00）")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def format_version(parts) -> str:
    """三元组 → 规范字符串（修订段补零到两位）。"""
    major, minor, patch = parts
    return f"{int(major)}.{int(minor):02d}.{int(patch):02d}"


def compare_versions(a: str, b: str) -> int:
    """a>b 返回 1、a<b 返回 -1、相等 0。绝不按字符串比。"""
    pa, pb = parse_version(a), parse_version(b)
    return (pa > pb) - (pa < pb)


def version_from_file(path: Path) -> str:
    """从 hive.py 文件读 VERSION 常量。

    升级刚完成时**当前进程的 VERSION 还是旧值**，必须读盘才知道新版本。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return m.group(1) if m else ""


# --------------------------------------------------------------------------- #
# 集群升级：主控发布 → 子节点检索 → 按策略升级
#
# 发布信息走协调仓 main 根目录的 release.json（git 即通道，不新增服务）：
#   {version, commit, published_at, published_by, notes}
# 子节点 fetch 后对比本地 VERSION；apply 只做 ff-only 快进，脏工作区一律拒绝。
# --------------------------------------------------------------------------- #

RELEASE_FILE = "release.json"
UPGRADE_POLICIES = ("follow", "manual", "never")
DEFAULT_UPGRADE_POLICY = "follow"
UPGRADE_STATE_ENV = "HIVE_UPGRADE_STATE"
UPGRADE_POLICY_ENV = "HIVE_UPGRADE_POLICY"
# 主控「一键节点升级」向单台子节点下发的等待上限（秒）。一次 apply 就是一次
# git fetch + ff 快进，正常几秒；给足 5 分钟，只是别让一台卡死的机器把整轮
# 下发拖成无限等（其余节点在它之前已经完成，没必要陪等）。
UPGRADE_ROLLOUT_TIMEOUT = 300.0


def upgrade_state_dir() -> Path:
    """升级回滚点目录；HIVE_UPGRADE_STATE 可覆盖（测试 / 多实例隔离）。"""
    return Path(os.environ.get(UPGRADE_STATE_ENV)
                or (DEFAULT_STATE / "upgrade")).expanduser()


def release_info(hive_dir: Path, ref: str = "origin/main") -> dict | None:
    """读协调仓某个 ref 上的 release.json；不存在/坏 JSON 返回 None。"""
    p = git(["show", f"{ref}:{RELEASE_FILE}"], hive_dir, check=False)
    if p.returncode != 0 or not (p.stdout or "").strip():
        return None
    try:
        data = json.loads(p.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def upgrade_policy() -> str:
    """本机升级策略：follow（默认，听从主控）/ manual（要 --yes 确认）/ never。

    环境变量 `HIVE_UPGRADE_POLICY` 优先，其次 `~/.hive/cluster/config.json`
    的 `upgrade_policy`，都没有就 follow —— 「默认听从主控的指令」。
    """
    raw = (os.environ.get(UPGRADE_POLICY_ENV) or "").strip().lower()
    if raw in UPGRADE_POLICIES:
        return raw
    val = str(_cluster_saved_config().get("upgrade_policy") or "").strip().lower()
    return val if val in UPGRADE_POLICIES else DEFAULT_UPGRADE_POLICY


class ResultWriteError(StoreCallError):
    """结果写进 leader store 失败（可重试），保留原始错误分类与 code/http。

    T-0296：旧 `store_result()` 把 `HiveError` 吞成 `None`，`cmd_submit` 又不看
    返回值，于是「集群换届 / 无主 → store 409」时 submit 照样打印
    `T-xxxx done by ...` —— 卡在 Git 上看着是完成了，store 里却没有结果行，
    租约一过期就被重新派发。T-0250 / T-0252 都踩过这个假成功。

    这个异常就是「不许装作成功」的信号：调用方必须显式处理，不许静默吞掉。
    """


class LeaseFenced(HiveError):
    """租约已被回收 / 被别的 agent 接管：本次结果写入被 fencing 拒绝。

    纯 Git 模型里，claim/<tid> 分支的原子 push 决定「谁在跑」，但一个卡住的旧
    worker 可能在租约被回收、卡已被重新领取之后才醒来写结果。仅靠 res 分支的
    force push 是拦不住的（它会顶掉别人的结果）。所以提交结果前必须用**当前
    claim 的 lease_id** 做一次 fencing 校验；不匹配就整条结果拒收，而不是覆盖。
    """


class _CaptureToFileProxy:
    """hive.py 内的 subprocess 兼容层：capture_output 改走临时文件。

    管道写端会被子进程 fork 出的后代继承，communicate() 等所有写端关闭（EOF）
    才返回；后代长寿时 run() 永久阻塞（T-0285，Windows/Linux 一致）。临时文件
    没有 EOF 等待：直接子进程退出即可读，后代继续写只影响之后的内容，不妨碍
    本次返回。与 cmd_dashboard 的处理同一口径。

    对外契约不变：hive.run() 仍按 capture_output=True + encoding/errors 调用，
    subprocess 的其它属性/方法原样透传，既有护栏（T-0143 编码、T-0206 无窗口、
    T-0145 超时）无需改动。
    """

    def __getattr__(self, name):
        return getattr(_subprocess, name)

    def run(self, *popenargs, input=None, capture_output=False,
            timeout=None, check=False, **kwargs):
        if not capture_output or kwargs.get("stdout") is not None \
                or kwargs.get("stderr") is not None:
            return _subprocess.run(*popenargs, input=input, timeout=timeout,
                                   check=check, **kwargs)
        encoding = kwargs.get("encoding") or "utf-8"
        errors = kwargs.get("errors") or "replace"
        with tempfile.TemporaryFile() as fout, tempfile.TemporaryFile() as ferr:
            p = _subprocess.run(*popenargs, input=input, timeout=timeout,
                                stdout=fout, stderr=ferr, check=False, **kwargs)
            fout.seek(0)
            ferr.seek(0)
            out = (fout.read() or b"").decode(encoding, errors)
            err = (ferr.read() or b"").decode(encoding, errors)
        cp = _subprocess.CompletedProcess(getattr(p, "args", popenargs),
                                          p.returncode, out, err)
        if check and cp.returncode != 0:
            raise _subprocess.CalledProcessError(
                cp.returncode, cp.args, output=out, stderr=err)
        return cp


# hive.py 内部所有 subprocess 调用都经这一层；捕获路径不再用 PIPE。
subprocess = _CaptureToFileProxy()


def run(cmd, cwd=None, check=True, input=None, timeout=None, shell=False, env=None):
    # 钉死 utf-8，别让编码跟着 locale 跑（T-0143）。
    #
    # text=True 的隐含语义是「stdin/stdout 都用 locale 编码」。Windows 上 locale
    # 是 cp936，于是 commit_file_to_ref 用 `git hash-object -w --stdin` 送进去的
    # 结果 JSON 会按 GBK 落盘（实测 results/T-0142.json 全是 GBK 字节）；Linux 侧
    # 再 `git show` 取回、按 UTF-8 解码就直接 UnicodeDecodeError，status / doctor
    # 整条命令崩掉。
    #
    # 两侧一起收口：encoding 保证写进去的永远是 UTF-8（治本，跨平台同一份编码），
    # errors 保证读进来的非法字节只替换不抛异常（兜底，最坏显示 U+FFFD，而不是
    # 整个看板消失）。所有外部命令都走这一个出口，所以只改这里。
    # 注意：stdin 绝对不能走 text=True。Windows 的文本模式会把送进去的
    # \n 改写成 \r\n，于是 `git hash-object -w --stdin` 落盘的 blob 里多出
    # CR —— 同一份 JSON 在 Windows 上和 Linux 上字节不同，跨平台 diff 全乱。
    # 给了 input 就走二进制 stdin，输出侧自己按 UTF-8 解码。
    raw_input = input.encode("utf-8") if isinstance(input, str) else input
    # 全仓命令出口：Windows 上加 CREATE_NO_WINDOW（T-0206），git/tasklist/pytest
    # 这些 console 程序就不会各自新建可见控制台。非 Windows 上恒为空 dict。
    #
    # stdin 必须显式给成 DEVNULL（T-0261）：不传时子进程继承父进程 stdin，
    # git 派生的 receive-pack / upload-pack 后代会一直握着这个 fd；capture_output
    # 内部走 communicate()，等管道 EOF 才能返回，写端被活着的后代握着 → 永久挂死
    # （2026-11-06 实测 tests/test_watchdog.py 3/3 exit=124，测试全绿但进程不退）。
    #
    # stdout/stderr 也不再由本函数直接持有 PIPE：后代继承写端会让 communicate()
    # 等不到 EOF（T-0285）。调用契约保持不变（仍是 capture_output=True），由
    # 模块级 _CaptureToFileProxy 把输出落到临时文件，见类文档。
    try:
        if raw_input is None:
            p = subprocess.run(
                cmd, cwd=str(cwd) if cwd else None, text=True,
                encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, capture_output=True,
                timeout=timeout, shell=shell, env=env,
                **no_window_kwargs(),
            )
        else:
            # 有 input 时 subprocess 自己把 stdin 设成 PIPE，不能再显式传 stdin
            # （stdin and input arguments may not both be used）。
            p = subprocess.run(
                cmd, cwd=str(cwd) if cwd else None, text=False, input=raw_input,
                capture_output=True, timeout=timeout, shell=shell, env=env,
                **no_window_kwargs(),
            )
    except subprocess.TimeoutExpired:
        # timeout=None 永远不会走到这里；一旦设了超时，就必须把「挂住」变成
        # 一条人能看懂、能行动的 HiveError，而不是无限等或裸 TimeoutExpired。
        text = cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)
        err = HiveError(
            f"命令超时（{timeout} 秒内未返回，已终止）: {text}\n"
            f"如果是网络类 git 操作（fetch/push/clone/ls-remote），说明远端不可达"
            f"或网络中断；先用 `git remote -v` 确认远端地址，再检查连通性"
            f"（ping / curl）后重试。"
        )
        err.timed_out = True
        raise err from None
    if check and p.returncode != 0:
        raise HiveError(
            f"命令失败({p.returncode}): {cmd if isinstance(cmd, str) else ' '.join(cmd)}\n"
            f"{p.stderr.strip()[-2000:]}"
        )
    return p


# 进程内 git 互斥锁：worker 并发跑多张卡时，多个任务线程会同时 fetch / 建 worktree /
# commit **同一个**代码仓，而 git 对这些是竞争写（实测并发 `git worktree add` 会以
# 退出码 255 互踩，导致某张卡「创建 worktree 失败」）。用一把全局锁把它们串起来；
# 只锁 git 通道，不锁 run()：agent 调用（Popen）与 verify 命令仍并行，不影响吞吐。
_GIT_LOCK = threading.RLock()


def git(args, cwd, check=True, input=None, timeout=None):
    with _GIT_LOCK:
        return run(["git", *args], cwd=cwd, check=check, input=input,
                   timeout=timeout)


def git_ok(args, cwd) -> bool:
    return git(args, cwd, check=False).returncode == 0


def net_timeout() -> float | None:
    """网络类 git 操作的超时秒数；HIVE_NET_TIMEOUT 可覆盖，<= 0 表示不限制。"""
    raw = (os.environ.get(NET_TIMEOUT_ENV) or "").strip()
    if not raw:
        return NET_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        log(f"{NET_TIMEOUT_ENV}={raw!r} 不是数字，按默认 {NET_TIMEOUT_S:g}s 处理")
        return NET_TIMEOUT_S
    return value if value > 0 else None


# -- T-0216：fetch 前置比对（remote_head + fetch_if_changed） -------------- #

# 进程内 ls-remote 结果缓存：{str(Path): (timestamp, remote_sha)}
# 看板 30s 一轮、多仓 sync 时不至于 3×N 次往返。
_ls_remote_cache: dict[str, tuple[float, str]] = {}

# 探测明确回「没有凭据」的仓：{str(Path)}。这些仓再 fetch 也只会把
# 120s 的 HIVE_NET_TIMEOUT 整整等满（凭据管理器弹不出来也不返回），
# 于是每轮 sync 都多挂两分钟 —— 2026-11-24 的 lighthive 就是这样。
# 探测成功一次就把路径从集合里摘掉，凭据补上后自动恢复。
_auth_missing: set[str] = set()
_AUTH_ERROR_TOKENS = (
    "could not read username", "could not read password",
    "terminal prompts disabled", "authentication failed",
    "permission denied", "403 forbidden", "401 unauthorized",
)


def remote_head(path: str | Path) -> str:
    """`git ls-remote origin refs/heads/main refs/heads/master` 取回远端主线 SHA。

    超时 10s，GIT_TERMINAL_PROMPT=0（交互提示绝对不能弹出来）。
    失败/分支不存在返回空串 ""。
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    key = str(Path(path).expanduser())
    try:
        # `-c credential.helper=`：只做探测，不该把凭据管理器叫起来。
        # 无界面的会话里它会一直等一个永远不出现的输入框，把 10s 超时
        # 变成 120s 的 fetch 空转。
        p = run(["git", "-c", "credential.helper=", "ls-remote", "origin",
                 "refs/heads/main", "refs/heads/master"],
                cwd=str(path), check=False, timeout=10.0, env=env)
    except Exception:
        return ""
    if p.returncode != 0 or not (p.stdout or "").strip():
        blob = f"{p.stderr or ''}\n{p.stdout or ''}".lower()
        if any(tok in blob for tok in _AUTH_ERROR_TOKENS):
            _auth_missing.add(key)
        else:
            _auth_missing.discard(key)
        return ""
    _auth_missing.discard(key)
    # ls-remote 输出两行：`<sha>\trefs/heads/main` 和 `<sha>\trefs/heads/master`
    # 取第一个非空行的 SHA（main 优先；有些仓只有 master）。
    for line in (p.stdout or "").strip().splitlines():
        sha = line.split("\t", 1)[0].strip()
        if sha:
            return sha
    return ""


def fetch_if_changed(path: str | Path, ttl: float = FETCH_IF_CHANGED_TTL_S) -> bool:
    """远端主线 SHA 变了才 fetch；没变就不启动 fetch 子进程。

    流程：
      1. HIVE_FETCH_ALWAYS=1 → 无条件 fetch，返回 True。
      2. 进程内 TTL 内 → 直接返回上次结论（不跑 ls-remote）。
      3. remote_head() 拿远端 SHA；和本地 refs/remotes/origin/main（或 master）比对。
      4. 相同 → 返回 False（不需要 fetch）。
      5. 不同 / ls-remote 失败 → 回落无条件 fetch，返回 True。

    返回 True 表示执行了 fetch（或要求调用方执行 fetch）；False 表示远端没变，
    调用方不需要再 fetch。
    """
    # 回退阀：环境变量强制每次都 fetch
    if (os.environ.get(FETCH_ALWAYS_ENV) or "").strip() in ("1", "true", "always"):
        return True

    path = Path(path).expanduser()
    key = str(path)
    now_s = time.monotonic()

    # 进程内 TTL：直接返回上次结论
    cached = _ls_remote_cache.get(key)
    if cached is not None:
        ts, sha = cached
        if now_s - ts < ttl:
            return sha != ""  # 缓存里有有效 SHA → 没变，不需要 fetch

    # 本地已知的 origin/main（或 master）SHA
    local_sha = (rev_parse(path, "refs/remotes/origin/main")
                 or rev_parse(path, "refs/remotes/origin/master") or "")

    # ls-remote 拿远端 SHA
    remote_sha = remote_head(path)

    # 远端明确要凭据而本机没有 → 再 fetch 也只是把超时等满，直接跳过。
    if key in _auth_missing:
        _ls_remote_cache[key] = (now_s, "")
        return False

    # ls-remote 失败 → 回落无条件 fetch（网络抖动不能让跨机卡消失）
    if not remote_sha:
        _ls_remote_cache[key] = (now_s, "")  # 缓存失败结论，TTL 内不再重试
        return True

    # 写入缓存
    _ls_remote_cache[key] = (now_s, remote_sha)

    # 远端 SHA 和本地缓存的 origin/main 一致 → 没变，不需要 fetch
    if remote_sha == local_sha:
        return False

    return True


def _env_number(name: str, default, cast, minimum: float = 0.0):
    """读一个非负数字环境变量；空/非法/越界都退回默认值并留一条 log。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError):
        log(f"{name}={raw!r} 不是数字，按默认 {default} 处理")
        return default
    if value < minimum:
        log(f"{name}={raw!r} 小于 {minimum}，按默认 {default} 处理")
        return default
    return value


def status_push_interval() -> int:
    """agent 主动上报进度的间隔（秒）；HIVE_STATUS_PUSH_S 可覆盖，默认 60。

    比租用心跳（lease//3 分钟，默认 60 分钟）快得多：心跳只用来判死活，
    这个决定看板多久能看到一次进度。设 0 表示关闭周期上报（只留里程碑）。
    """
    return int(_env_number("HIVE_STATUS_PUSH_S", 60, int, minimum=0))


STATUS_GIT_ENV = "HIVE_STATUS_GIT"


def status_git_mode() -> str:
    """进度是否还写 Git。

    * ``auto``（默认）：只有里程碑、且本机集群不可用时才写一次；
    * ``always``：旧行为，每次上报都 force push ``status/<tid>``（排障用）；
    * ``never``：永不写 Git，只走集群/HTTP。

    返回 ``auto`` / ``always`` / ``never``；非法值按 ``auto``。
    """
    raw = (os.environ.get(STATUS_GIT_ENV) or "auto").strip().lower()
    if raw in ("1", "true", "yes", "on", "always"):
        return "always"
    if raw in ("0", "false", "no", "off", "never"):
        return "never"
    return "auto"


def claim_backoff_config() -> dict:
    """本次 claim 的退避参数快照。

    每次 claim 读一次，避免重试途中环境变量被改而出现前后不一致。
    读取模块常量（而不是写死数字），测试可以直接 monkeypatch。
    """
    base = _env_number(CLAIM_BACKOFF_BASE_ENV, CLAIM_BACKOFF_BASE_S, float)
    top = _env_number(CLAIM_BACKOFF_MAX_ENV, CLAIM_BACKOFF_MAX_S, float)
    if top < base:
        top = base
    ratio = _env_number(CLAIM_BACKOFF_JITTER_ENV, CLAIM_BACKOFF_JITTER, float)
    ratio = min(1.0, max(0.0, ratio))
    retries = _env_number(CLAIM_MAX_RETRIES_ENV, CLAIM_MAX_RETRIES, int)
    return {"base": base, "max": top, "jitter": ratio, "retries": int(retries)}


def claim_backoff_delay(attempt: int, cfg: dict | None = None,
                        rng=None) -> float:
    """第 attempt 次重试前该睡多久（attempt 从 1 开始）。

    指数增长：base * 2**(attempt-1)，再叠加一个 [0, jitter*base] 的随机量；
    单次结果不超过 max。抖动取「只加不减」，所以只要没撞到上限，间隔就是
    严格递增的（隐藏测试里不用靠运气）。
    """
    cfg = cfg or claim_backoff_config()
    attempt = max(1, int(attempt))
    # 防止 attempts 极大时 2**n 把 float 撑爆；反正最后都会被 max 截断
    nominal = cfg["base"] * (2 ** min(attempt - 1, 60))
    jitter = (rng or random).uniform(0.0, cfg["jitter"] * nominal)
    return min(cfg["max"], nominal + jitter)


def _claim_sleep(seconds: float) -> None:
    """独立一层是为了测试能替换掉真实等待；KeyboardInterrupt 会原样向上冒。"""
    time.sleep(seconds)


# --------------------------------------------------------------------------- #
# 结果写入 leader store 的退避重试（T-0296）
#
# `submit` 是 agent 交付的**唯一收口**。结果写不进 store 却不报错，会造出
# 「Git 上看着 done / store 里没有结果行」的长期不一致：看板看不到、`close/land`
# 不执行、租约一过期同一张卡又被派一遍（T-0250 / T-0252 踩过）。
# 所以结果写入不做 best-effort：固定次数 + 递增间隔重试，最终失败必须让调用方
# 看见（抛 ResultWriteError / 返回非 0），绝不静默。
#   HIVE_RESULT_WRITE_RETRIES  最多重试几次（默认 3；总尝试次数 = 1 + 这个数）
#   HIVE_RESULT_WRITE_BASE     第一次退避的基数（秒，默认 2 → 2s/4s/8s）
# --------------------------------------------------------------------------- #
RESULT_WRITE_RETRIES = 3
RESULT_WRITE_BASE_S = 2.0
RESULT_WRITE_RETRIES_ENV = "HIVE_RESULT_WRITE_RETRIES"
RESULT_WRITE_BASE_ENV = "HIVE_RESULT_WRITE_BASE"


def result_write_backoff_config() -> dict:
    """本次结果写入的退避参数快照（环境变量可覆盖，模块常量供测试替换）。"""
    base = _env_number(RESULT_WRITE_BASE_ENV, RESULT_WRITE_BASE_S, float)
    retries = _env_number(RESULT_WRITE_RETRIES_ENV, RESULT_WRITE_RETRIES, int)
    return {"base": base, "retries": int(retries)}


def result_write_delays(cfg: dict | None = None) -> list[float]:
    """每次重试前该睡多久：base * 2**i（默认 2, 4, 8）。"""
    cfg = cfg or result_write_backoff_config()
    return [round(cfg["base"] * (2 ** i), 3) for i in range(int(cfg["retries"]))]


def _result_write_sleep(seconds: float) -> None:
    """独立一层：测试替换掉真实等待；KeyboardInterrupt 原样向上冒。"""
    time.sleep(seconds)


# --------------------------------------------------------------------------- #
# 集群（hive_cluster.py）的本地发布通道
#
# 这一层是**可选加速**：git 仍然是 claim/result 的唯一真相。集群没起、端口不通、
# 版本不匹配都只影响「别人多快看到进度」，绝不影响任务本身。所以这里所有函数
# 都是 best-effort、短超时、不抛异常。
# --------------------------------------------------------------------------- #
CLUSTER_DEFAULT_PORT = _PORT_CLUSTER
CLUSTER_PORT_ENV = _CLUSTER_PORT_ENV
CLUSTER_DISCOVERY_DEFAULT_PORT = _PORT_CLUSTER_DISCOVERY
CLUSTER_STATE_ENV = "HIVE_CLUSTER_STATE"


def cluster_state_dir() -> Path:
    return Path(os.environ.get(CLUSTER_STATE_ENV)
                or (DEFAULT_STATE / "cluster")).expanduser()


def _cluster_saved_config() -> dict:
    try:
        data = json.loads((cluster_state_dir() / "config.json").read_text(
            encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cluster_port() -> int:
    raw = (os.environ.get(CLUSTER_PORT_ENV) or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    saved = _cluster_saved_config()
    try:
        return int(saved.get("port") or CLUSTER_DEFAULT_PORT)
    except (TypeError, ValueError):
        return CLUSTER_DEFAULT_PORT


def cluster_token() -> str:
    token = (os.environ.get("HIVE_CLUSTER_TOKEN") or "").strip()
    if token:
        return token
    saved = _cluster_saved_config()
    return str(saved.get("token") or "")


def cluster_url(path: str = "") -> str:
    suffix = path.lstrip("/")
    return f"http://127.0.0.1:{cluster_port()}/api/cluster/{suffix}"


def _cluster_http(method: str, path: str, payload=None,
                  timeout: float = 1.0, url: str = ""):
    """访问集群；返回 (code, dict) 或 (None, None)。失败完全静默。

    `url` 非空时访问那台**远端节点**（主控一键升级要用它逐个下发），
    为空仍是本机集群 —— 老调用点的行为一点不变。
    """
    # 测试进程默认不碰本机 8788：开发者一边跑测试、一边跑着真集群时，
    # 单测里的 claim 不该把租约/进度写进真实集群。专项测试显式放行。
    if (os.environ.get("PYTEST_CURRENT_TEST")
            and not os.environ.get("HIVE_CLUSTER_ALLOW_TEST")):
        return None, None
    from urllib import request as _request
    import urllib.error as _urlerror
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    token = cluster_token()
    if token:
        headers["X-Hive-Cluster-Token"] = token
    target = (str(url).rstrip("/") + "/api/cluster/" + str(path).lstrip("/")
              if url else cluster_url(path))
    req = _request.Request(target, data=data, headers=headers,
                           method=method)
    try:
        opener = _request.build_opener(_request.ProxyHandler({}))
        with opener.open(req, timeout=max(0.1, float(timeout))) as resp:
            raw = resp.read()
            return getattr(resp, "status", resp.getcode()), json.loads(
                raw.decode("utf-8")) if raw else None
    except _urlerror.HTTPError as exc:
        try:
            raw = exc.read()
            return exc.code, (json.loads(raw.decode("utf-8")) if raw else None)
        except Exception:  # noqa: BLE001
            return exc.code, None
    except Exception:  # noqa: BLE001  连不上/超时都当集群没起
        return None, None


def _node_store_summary(base: str, timeout: float = 0.8) -> dict | None:
    """读某个集群节点的 store 摘要；不可达/超时返回 None（体检不该被卡住）。"""
    from urllib import request as _request
    try:
        headers = {"Accept": "application/json"}
        token = cluster_token()
        if token:
            headers["X-Hive-Cluster-Token"] = token
        req = _request.Request(str(base).rstrip("/") +
                               "/api/cluster/store/state",
                               headers=headers, method="GET")
        opener = _request.build_opener(_request.ProxyHandler({}))
        with opener.open(req, timeout=max(0.2, float(timeout))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("summary") if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001  节点离线是常态，不该让 doctor 失败
        return None


def cluster_available(timeout: float = 0.3) -> bool:
    """本机集群是否在线（只探 health，免 token、短超时）。"""
    code, _ = _cluster_http("GET", "health", timeout=timeout)
    return code == 200


# --------------------------------------------------------------------------- #
# 控制面（hive_control）本地 socket 上报（T-0313）
#
# 母文档 §2.3：Worker 不直接发网络包，只写本地 serve。三处集群上报钩子在原有
# HTTP 上报之外，best-effort 把事件映射成 StateEntry 交给 WorkerClient.report()；
# report() 只做内存入队（I6/G1），connect/send 在后台线程。任何异常（导入失败、
# socket 不存在、队列满、卡面读不到）都静默，绝不影响原 HTTP 返回值。
# --------------------------------------------------------------------------- #
_CONTROL_REPORTER: object | None = None

# 进度状态 → 控制面枚举。running/verifying 归 running；done 归 released；
# 其余（failed/blocked/needs_review/conflict/closed…）归 steady（暂停等待）。
_PROGRESS_STATE_MAP = {
    "running": "running",
    "verifying": "running",
    "done": "released",
}


def _control_reporter():
    """懒加载 WorkerClient 单例；构造失败/缺模块返回 None（调用方静默跳过）。"""
    global _CONTROL_REPORTER
    if _CONTROL_REPORTER is not None:
        return _CONTROL_REPORTER
    try:
        from hive_control.worker_sock import WorkerClient
        from hive_control.config import default_socket_path
        agent = (os.environ.get("HIVE_AGENT") or "").strip() or "worker"
        _CONTROL_REPORTER = WorkerClient(agent, default_socket_path())
    except Exception:  # noqa: BLE001  缺模块/构造异常都不影响原逻辑
        _CONTROL_REPORTER = None
    return _CONTROL_REPORTER


def _control_card(tid: str) -> dict:
    """按当前协调仓目录读卡面；读不到返回空 dict（best-effort 兜底）。

    控制面上报路径必须保持纯本地：不触发 Git fetch / 网络拉取，也不读本机
    store 覆盖（测试与冷启动场景下都不该为一条进度上报去碰网络）。
    """
    try:
        hive_dir = os.environ.get("HIVE_DIR", ".").strip() or "."
        paths = iter_card_paths(hive_dir, tid)
        if not paths:
            return {}
        p = paths[0]
        data, _ = parse_card(p)
        return data or {}
    except Exception:  # noqa: BLE001  卡面缺失/解析失败都不该打断上报
        return {}


def _control_owner(tid: str, payload: dict, card: dict) -> str:
    owner = str(payload.get("agent") or "").strip()
    if owner:
        return owner
    owner = str(card.get("owner") or "").strip()
    return owner or "unknown"


def _control_project(payload: dict, card: dict) -> str:
    project = str(payload.get("repo") or "").strip()
    if project:
        return project
    project = str(card.get("repo") or "").strip()
    return project or "hive"


def _control_entry(tid: str, state: str, payload: dict, card: dict) -> object | None:
    """把钩子事件映射成 StateEntry；字段不全/构造失败返回 None。"""
    try:
        from hive_control.model import StateEntry
        project = _control_project(payload, card)
        owner = _control_owner(tid, payload, card)
        if not tid or not project:
            return None
        return StateEntry(
            project=project,
            tid=str(tid),
            version=0,
            incarnation=0,
            owner_agent=owner,
            state=state,
            dna=False,
            updated_at=int(time.time() * 1000),
        )
    except Exception:  # noqa: BLE001  映射/构造异常静默跳过
        return None


def _control_report(tid: str, state: str, payload: dict) -> None:
    """best-effort 入队一条控制面条目；任何失败都不抛、不阻塞。"""
    try:
        reporter = _control_reporter()
        if reporter is None:
            return
        card = _control_card(str(tid))
        entry = _control_entry(str(tid), state, payload or {}, card)
        if entry is not None:
            reporter.report(entry)
    except Exception:  # noqa: BLE001  入队/队列满都不影响原返回值
        pass


def cluster_publish_progress(payload: dict) -> bool:
    code, _ = _cluster_http("POST", "push", payload, timeout=0.8)
    ok = code == 200
    try:
        tid = str(payload.get("task") or "")
        raw_state = str(payload.get("state") or "").strip()
        state = _PROGRESS_STATE_MAP.get(raw_state, "steady")
        _control_report(tid, state, payload)
    except Exception:  # noqa: BLE001  控制面通道失败不影响原返回值
        pass
    return ok


def cluster_publish_lease(payload: dict) -> bool:
    code, _ = _cluster_http("POST", "lease", payload, timeout=0.8)
    ok = code == 200
    try:
        tid = str(payload.get("task") or "")
        _control_report(tid, "claimed", payload)
    except Exception:  # noqa: BLE001
        pass
    return ok


def cluster_release_lease(tid: str) -> bool:
    if not tid:
        return False
    code, _ = _cluster_http("POST", "release", {"task": tid,
                                                "reason": "worker-finished"},
                            timeout=0.5)
    ok = code == 200
    try:
        _control_report(str(tid), "released", {"task": tid})
    except Exception:  # noqa: BLE001
        pass
    return ok


def cluster_publish_event(etype: str, task: str = "", data: dict | None = None) -> bool:
    """把一条控制面事件发给本机集群；失败静默（git 仍是兜底）。"""
    if not etype:
        return False
    code, _ = _cluster_http("POST", "event",
                            {"type": etype, "task": task, "data": data or {}},
                            timeout=1.0)
    return code == 200


def cluster_state() -> dict | None:
    """读本机集群状态；没起/超时返回 None（调用方按“无集群”处理）。"""
    code, data = _cluster_http("GET", "state", timeout=0.8)
    if code != 200 or not isinstance(data, dict):
        return None
    state = data.get("state")
    return state if isinstance(state, dict) else data


CLAIM_BACKEND_ENV = "HIVE_CLAIM_BACKEND"
STORE_LEASE_MINUTES = 10


def store_lease_minutes_of(card: dict) -> int:
    """store 后端的租约时长：与 git 后端同口径读卡面 lease_minutes。

    T-0387：之前 claim/续租硬编码 STORE_LEASE_MINUTES（10 分钟），卡面的
    lease_minutes 形同虚设——没有常驻心跳的 GUI/manual agent 领卡 10 分钟
    必被判超时（doubao-win 领 T-0387 的租约恰好 600s，续租一次都没发生）。
    卡面没写时才退回 STORE_LEASE_MINUTES 兜底。
    """
    return int((card or {}).get("lease_minutes") or STORE_LEASE_MINUTES)


def card_from_origin(repo: Path, tid: str) -> dict | None:
    """直接读 ``origin/main`` 上的卡面，绕过可能陈旧的本机工作区副本。

    T-0423 的现场根因就在这里：`Worker.claim` 读的是**工作区文件**，而
    `sync_main` 出于保人改动的考虑，落后且脏时不 reset、本地领先时也不动，
    fetch 失败还会被吞掉——于是「卡面写了 300、工作区还是 10 分钟之前那一版」
    完全可能。读不到（新卡还没推/没 fetch）一律返回 None，由调用方兜底。
    """
    # 默认组先读（零迁移路径，最常见）；本地存在项目目录时再按目录试，
    # 或者卡面里带 project 字段时直接按该字段定位。
    projects = [DEFAULT_PROJECT]
    for p in iter_card_paths(repo, tid):
        projects.append(project_of_dir(p, repo))
    text, rel = None, card_relpath(tid)
    for project in dict.fromkeys(projects):
        candidate = card_relpath(tid, project)
        raw = read_ref_file(repo, "origin/main", candidate)
        if isinstance(raw, str) and raw.strip():
            text, rel = raw, candidate
            break
    if text is None:
        return None
    try:
        data, body = parse_card_text(text, f"origin/main:{rel}")
    except HiveError:
        return None           # 远端卡面坏掉不该让领卡整体崩掉
    data["_body"] = body
    data["_path"] = Path(repo) / rel
    return data


def store_lease_minutes_for(repo: Path, tid: str, card: dict | None = None) -> int:
    """T-0423：store 后端 claim / 心跳 / 续租统一用这个取租约分钟数。

    取值的优先级（**卡面有值必须以卡面为准**，这是 T-0387 的主逻辑，不动）：

    1. 调用方给的本机卡面（通常就是 Git 工作区那份）里有 ``lease_minutes``；
    2. 本机卡面没写 → **回读 ``origin/main`` 的卡面**再取一次（T-0423 新增，
       挡住「工作区落后于 main」导致的 10 分钟兜底）；
    3. 两处都没写 → ``STORE_LEASE_MINUTES``（10 分钟）兜底，语义保持不变。

    只有第 2 步会多一次 `git show`，正常路径（卡面已写）零额外开销。
    """
    local = card if card is not None else (
        local_card_file(repo, tid) if repo is not None else None)
    # 缺失和写 0 一样算「没写」：0 分钟的租约本来也不成立，一律往上一层找。
    if int((local or {}).get("lease_minutes") or 0) > 0:
        return store_lease_minutes_of(local)
    if repo is None:              # 拿不到协调仓路径（纯单元桩）：只能按兜底走
        return STORE_LEASE_MINUTES
    fresh = card_from_origin(repo, tid)
    if int((fresh or {}).get("lease_minutes") or 0) > 0:
        log(f"{tid} 本机卡面缺 lease_minutes，已回读 origin/main 卡面取 "
            f"{store_lease_minutes_of(fresh)} 分钟")
        return store_lease_minutes_of(fresh)
    return STORE_LEASE_MINUTES


def local_card_file(repo: Path, tid: str) -> dict | None:
    """只读工作区里的 ``tasks/<tid>.md`` / ``tasks/<project>/<tid>.md``；没有就 None。"""
    paths = iter_card_paths(repo, tid)
    if not paths:
        return None
    p = paths[0]
    try:
        data, body = parse_card(p)
    except HiveError:
        return None
    data["_body"], data["_path"] = body, p
    data.setdefault("project", project_of_dir(p, repo))
    return data


_STORE_CACHE: dict[str, object] = {}
_CLAIM_BACKEND_CACHE: str | None = None
_STORE_PATH_CACHE: Path | None = None


def claim_backend() -> str:
    global _CLAIM_BACKEND_CACHE
    raw = (os.environ.get(CLAIM_BACKEND_ENV) or "").strip().lower()
    if raw:
        return "store" if raw == "store" else "git"
    if _CLAIM_BACKEND_CACHE is None:
        saved = str(_cluster_saved_config().get("claim_backend") or "git").lower()
        _CLAIM_BACKEND_CACHE = "store" if saved == "store" else "git"
    return _CLAIM_BACKEND_CACHE


def store_db_path() -> Path:
    global _STORE_PATH_CACHE
    raw = (os.environ.get("HIVE_STORE_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    if _STORE_PATH_CACHE is None:
        saved = _cluster_saved_config().get("store_path")
        _STORE_PATH_CACHE = (Path(saved).expanduser() if saved
                             else cluster_state_dir() / "hive.db")
    return _STORE_PATH_CACHE


def local_store():
    """本机 SQLite 只读句柄（进程内缓存）；文件不存在返回 None。"""
    path = store_db_path()
    if not path.exists():
        return None
    key = str(path)
    obj = _STORE_CACHE.get(key)
    if obj is None:
        try:
            from hive_store import Store
            obj = Store(path, node_id="local")
            _STORE_CACHE[key] = obj
        except Exception:  # noqa: BLE001
            return None
    return obj


def store_lease_active(claim) -> bool:
    """store 里的租约是否仍然有效（lease_until 是 epoch 秒）。

    认不出数字就当「没有有效租约」——宁可退回 Git 卡面，也不拿脏数据覆盖。
    """
    if not isinstance(claim, dict):
        return False
    try:
        until = float(claim.get("lease_until"))
    except (TypeError, ValueError):
        return False
    return until > time.time()


def overlay_store_state(card: dict, store) -> dict:
    """用 store 的运行时 state/owner/retries 覆盖 Git 卡面 —— **只在有有效租约时**。

    为什么必须加这个前提
    --------------------
    2026-10-30 实例：0.88 的看板把 5 张早已 `done` 的卡显示成
    `ready / assigned / submitted`（T-0001、T-0201~T-0204）。根因是 store 的
    `tasks` 表只记运行时状态，而这些卡的 `close / land` 是在 **Git 侧**完成的
    （Windows 那台 `claim_backend=git`），store 永远不知道；旧逻辑无条件用
    store 覆盖卡面，于是陈旧的 state 每次都把终态翻回去。两台机器同一个
    commit、同一份卡、同一份 results，面板却不一致。

    租约是唯一可信的运行时硬证据：有未过期租约 = 确实有 worker 正持有这张卡，
    此时 store 比卡面新；没有租约 = store 只剩簿记，**Git 卡面是权威**。
    """
    if not isinstance(card, dict) or store is None:
        return card
    tid = str(card.get("id") or "")
    if not tid:
        return card
    row = store.task(tid)
    if not row:
        return card
    if not store_lease_active(store.claim_info(tid)):
        return card
    out = dict(card)
    for key in ("state", "owner", "retries"):
        if row.get(key) not in (None, ""):
            out[key] = row[key]
    return out


def _classify_store_error(ecode: str, msg: str, http: int | None) -> str:
    """把 store 响应分成 no_task / taken / machine / unavailable / other。

    优先用结构化的 code；旧版 leader 没带 code，就用已知中文文案兜底，
    这样 follower 先升级也能正确识别「没有任务 T-xxxx」。
    """
    if ecode == "E_NO_TASK" or msg.startswith("没有任务 "):
        return "no_task"
    # T-0601：机器条件不符必须**先于** taken 判定 —— 它的文案里也可能出现
    # 「领取」二字，归成 taken 会让人去查一个根本不存在的持有者。
    if ecode == "E_MACHINE_MISMATCH" or "机器条件与" in msg:
        return "machine"
    if ecode == "E_TAKEN" or ("已被" in msg and "领取" in msg):
        return "taken"
    # 旧版 leader 没有 ingest 动作。中文兜底只留在这一个协议适配点，
    # 业务代码一律看 kind，不许再解析错误文案。
    if ecode == "E_UNKNOWN_ACTION" or msg.startswith("未知 store 动作"):
        return "unsupported"
    if (http is None or http in (502, 503, 504)
            or ecode.startswith("E_NO_QUORUM")
            or msg in ("没有主节点", "转发主节点失败", "store 未启用")
            or "集群不可用" in msg or "超时" in msg):
        return "unavailable"
    return "other"


def store_call(action: str, payload: dict, timeout: float = 3.0) -> dict:
    code, data = _cluster_http("POST", f"store/{action}", payload,
                               timeout=timeout)
    if code == 200 and isinstance(data, dict) and data.get("ok"):
        return data
    body = data if isinstance(data, dict) else {}
    ecode = str(body.get("code") or "")
    msg = str(body.get("error") or "")
    if not msg:
        msg = f"store {action} 失败（集群不可用/无主，HTTP {code}）"
    raise StoreCallError(msg, kind=_classify_store_error(ecode, msg, code),
                         code=ecode, http=code)


def store_claim(tid: str, agent: str, lease_minutes: int,
                machine_digest: str = "", force_deps: bool = False) -> dict:
    """store 领取（leader CAS）。`machine_digest` 给 leader 做锁上二次复核。

    旧 leader 不认识这个字段，多传一个键不影响它（JSON body 里的未知键被忽略），
    所以这条改动是**向前兼容**的。`force_deps=True` 用于人工强领未完成依赖的卡，
    会随 claim op 落进 store，事后可审计（T-0802）。
    """
    body = {
        "task": tid, "agent": agent, "lease_minutes": int(lease_minutes),
        "host": os.uname().nodename if hasattr(os, "uname")
        else os.environ.get("COMPUTERNAME", ""),
    }
    if machine_digest:
        body["machine_digest"] = str(machine_digest)
    if force_deps:
        body["force_deps"] = True
    return store_call("claim", body)


def store_lease(tid: str, agent: str, lease_id: str, minutes: int) -> dict:
    return store_call("lease", {"task": tid, "agent": agent,
                                "lease_id": lease_id, "minutes": int(minutes)})


def store_release(tid: str, agent: str, requeue: bool = True) -> dict | None:
    info = None
    try:
        store = local_store()
        info = store.claim_info(tid) if store else None
    except Exception:  # noqa: BLE001
        info = None
    lease_id = str((info or {}).get("lease_id") or "")
    try:
        return store_call("release", {"task": tid, "agent": agent,
                                      "lease_id": lease_id, "requeue": requeue})
    except HiveError:
        return None


def store_retry(tid: str, agent: str = "") -> dict:
    return store_call("retry", {"task": tid, "agent": agent})


def store_assign(tid: str, agent: str) -> dict:
    return store_call("assign", {"task": tid, "agent": agent})


def store_ingest_card(tid: str, card: dict) -> dict:
    """把本机 Git 卡面送进 leader store（缺行才插入，op 会复制到所有副本）。

    leader 只在进程启动时摄入一次卡，启动后新建的卡会缺行。这里让 follower
    在领卡遇到 E_NO_TASK 时把定义补上去，而不是靠人手工 POST store/assign。
    """
    clean = {k: v for k, v in (card or {}).items()
             if not str(k).startswith("_")}
    return store_call("ingest", {"task": tid, "card": clean})


def store_result(tid: str, agent: str, lease_id: str,
                 result: dict, retries: int | None = None,
                 sleeps: list[float] | None = None) -> dict:
    """把结果写进 leader store；**失败必抛 ResultWriteError，绝不返回 None**。

    T-0296：旧实现 `except HiveError: return None` 把「集群换届 / 无主 / 409」
    全部吞掉，调用方 `cmd_submit` 又不检查返回值，于是照样打印
    `T-xxxx done by ...` 并返回 0 —— 结果静默丢失。

    失败按 2s / 4s / 8s（可由 HIVE_RESULT_WRITE_BASE 改基数）重试
    `HIVE_RESULT_WRITE_RETRIES` 次（默认 3，总尝试 4 次），每次失败 emit 日志；
    仍然失败就抛出保留原始错误分类的 ResultWriteError，让调用方返回非 0。
    成功路径返回值与旧实现一致（store 的原始响应 dict）。

    `retries` / `sleeps` 仅供测试注入（覆盖环境变量与真实等待）。
    """
    cfg = result_write_backoff_config()
    attempts = (cfg["retries"] if retries is None else max(0, int(retries))) + 1
    delays = result_write_delays({"base": cfg["base"],
                                  "retries": attempts - 1})
    last: Exception | None = None
    kind, code, http = "other", "", None
    for attempt in range(1, attempts + 1):
        try:
            return store_call("result", {
                "task": tid, "agent": agent, "lease_id": lease_id,
                "status": str(result.get("status") or "done"),
                "payload": result,
            })
        except HiveError as exc:
            # 所有 HiveError 都算「这次没写进去」：StoreCallError 带分类，
            # 其它（超时、连接失败包装）也一样得重试，绝不放过。
            last = exc
            kind = str(getattr(exc, "kind", "") or "other")
            code = str(getattr(exc, "code", "") or "")
            http = getattr(exc, "http", None)
            if attempt >= attempts:
                break
            delay = delays[attempt - 1]
            log(f"{tid} 结果写入 leader store 失败（{kind}｜{exc}），"
                f"{delay:g}s 后重试（{attempt}/{attempts - 1}）")
            if sleeps is not None:
                sleeps.append(delay)
            _result_write_sleep(delay)
    assert last is not None        # attempts >= 1 且只有异常才会走到这里
    raise ResultWriteError(f"{tid} 结果写入 leader store 失败"
                           f"（已尝试 {attempts} 次）：{last}",
                           kind=kind, code=code, http=http) from last


def store_version(resp) -> str:
    """从 store 的动作回包里抠出一个能给人看的版本号/水位（拿不到就 ``"?"``）。"""
    if not isinstance(resp, dict):
        return "?"
    for key in ("version", "seq", "commit_seq", "store_commit_seq"):
        value = resp.get(key)
        if value not in (None, ""):
            return str(value)
    task = resp.get("task")
    if isinstance(task, dict):
        for key in ("version", "seq", "updated_seq"):
            if task.get(key) not in (None, ""):
                return str(task[key])
    return "?"


# --------------------------------------------------------------------------- #
# 结果待同步队列（T-0705）
#
# 现场：store 短暂不可用时 submit 只打一行「2s 后重试」，重试成功也没有一句
# 「写进去了」；失败时 Git 侧明明 done、store 侧还是 submitted，两边各说各话，
# 只能靠人 `hive result` 反查。这里补三件事：
#   1. 成功/失败都给**终态**，不再只留中间态日志；
#   2. 失败把结果落本地队列（一卡一文件，重放幂等），`hive store sync` 可补写；
#   3. doctor 把「本地有结果、store 缺结果」与「队列积压」一起列出来并给修复命令。
# --------------------------------------------------------------------------- #

STORE_QUEUE_DIRNAME = "store-queue"


def store_queue_dir(hive_dir) -> Path:
    return Path(hive_dir) / ".hive" / STORE_QUEUE_DIRNAME


def store_queue_path(hive_dir, tid: str) -> Path:
    return store_queue_dir(hive_dir) / f"{tid}.json"


def enqueue_store_result(hive_dir, tid: str, agent: str, lease_id: str,
                         result: dict, error: str = "") -> Path:
    """把没写进 store 的结果落本地队列；同一张卡只留一条（覆盖即幂等）。"""
    path = store_queue_path(hive_dir, tid)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "task": tid, "agent": agent, "lease_id": str(lease_id or ""),
        "status": str((result or {}).get("status") or "done"),
        "result": result, "error": str(error or ""),
        "queued_at": iso(), "attempts": 0,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)
    return path


def queued_store_results(hive_dir) -> list[dict]:
    """列出队列里的条目（坏的 JSON 也返回，带 ``_error``，方便人删）。"""
    out: list[dict] = []
    for p in sorted(store_queue_dir(hive_dir).glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            out.append({"task": p.stem, "path": str(p), "_error": str(exc)})
            continue
        if isinstance(data, dict):
            data.setdefault("task", p.stem)
            data["path"] = str(p)
            out.append(data)
    return out


def flush_store_queue(hive_dir, tasks=None, dry_run: bool = False,
                      retries: int = 0) -> dict:
    """把队列里的结果补写进 store；写成功才删文件（失败一律保留）。

    `retries=0` 表示每条只试一次 —— 补写是人工/定时触发，不该在命令行里
    连着等 2+4+8 秒；要更宽松就把调用方的重试留着（store_result 自己会退避）。
    """
    wanted = {str(t) for t in (tasks or []) if str(t)}
    report = {"synced": [], "failed": [], "kept": []}
    for item in queued_store_results(hive_dir):
        tid = str(item.get("task") or "")
        if wanted and tid not in wanted:
            continue
        if item.get("_error"):
            report["failed"].append((tid, f"队列文件损坏：{item['_error']}"))
            continue
        if dry_run:
            report["kept"].append((tid, item.get("queued_at") or ""))
            continue
        try:
            resp = store_result(tid, str(item.get("agent") or ""),
                                str(item.get("lease_id") or ""),
                                item.get("result") or {}, retries=retries,
                                sleeps=[])
        except ResultWriteError as exc:
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["last_error"] = str(exc)
            try:
                Path(item["path"]).write_text(
                    json.dumps({k: v for k, v in item.items() if k != "path"},
                               ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
            report["failed"].append((tid, str(exc)))
            continue
        try:
            Path(item["path"]).unlink()
        except OSError as exc:
            report["failed"].append((tid, f"已写入 store 但删队列文件失败：{exc}"))
            continue
        report["synced"].append((tid, store_version(resp)))
    return report


def record_store_result(hive_dir, tid: str, agent: str, lease_id: str,
                        result: dict) -> tuple[bool, str]:
    """写 store 并给**终态**：返回 ``(是否写入, 给人看的一句话)``。

    失败时同时落本地队列，并把队列路径写进这句话里 —— 调用方只需原样打印。
    """
    try:
        resp = store_result(tid, agent, lease_id, result)
    except ResultWriteError as exc:
        try:
            path = enqueue_store_result(hive_dir, tid, agent, lease_id, result,
                                        error=str(exc))
        except OSError as qexc:
            return False, (f"{tid} store 写入失败，且本地队列也写不进去"
                           f"（{qexc}）：{exc}")
        log(f"{tid} store 写入失败，已落本地队列 {path}")
        return False, (f"{tid} store 写入失败，已落本地队列 {path}"
                       f"（`hive store sync --task {tid}` 可补写）：{exc}")
    msg = f"{tid} store 写入成功（version={store_version(resp)}）"
    log(msg)
    return True, msg


def store_close(tid: str, done: bool = True, note: str = "") -> dict | None:
    try:
        return store_call("close", {"task": tid, "done": bool(done), "note": note})
    except HiveError:
        return None


def store_reopen_reset(tid: str, card: dict | None = None) -> dict:
    """reopen 的 store 侧清理：置回 ready，清掉陈旧结果 / 租约 / 归档待办。

    T-0535（T-0497 现场）：`cmd_reopen` 过去只改 Git 卡面、删 Git 侧 res/claim
    分支，**leader store 完全没动** —— store 里任务仍是 `done`、还留着归档结果，
    `hive_claim` 的 store 闸门（E_CLOSED / E_HAS_RESULT）直接把卡挡回去，只能
    人工 `store_retry`。这里把那次人工动作固化进 reopen 的正常路径。

    只走 store 协议里已有的动作（hive_store / hive_cluster 不在本卡可改路径内）：
      1. ingest 本机 Git 卡面：leader 起始后新建的卡可能缺行，retry 会补出一行
         只有 id 的占位记录；先把定义送进去，标题 / 仓库等字段不丢。已有行时
         ingest 只补定义，不动运行时 state。
      2. retry(clear_result=True)：tasks.state 写回 ready、owner 清空、claims 行
         删除、results 行删除 —— 归档结果随之消失，archive_pending 自然归零，
         于是 claim 不会再被「已关闭 / 已经有结果」挡住。

    副作用：store 的 `tasks.retries` 会像 retry 一样 +1（协议里唯一能清结果并
    置回 ready 的动作就是 retry；卡面 retries 不动，且只有「有有效租约」时
    store 的 retries 才覆盖卡面，不影响 claim/submit/land 的正常判定）。

    **失败一律抛出**：调用方必须在写 Git 卡面之前失败，否则就会留下
    「Git ready、store done」的半状态 —— 正是 T-0497 卡住人的那种状态。
    """
    if isinstance(card, dict):
        try:
            store_ingest_card(tid, card)
        except StoreCallError as exc:
            if exc.kind != "unsupported":
                raise
            # 旧版 leader 没有 ingest 动作：跳过补登记，retry 照样能置回 ready。
            log(f"{tid} 的 leader 不认识 ingest（旧协议），跳过补登记")
    out = store_call("retry", {"task": tid, "agent": "", "clear_result": True})
    # 写完必须核实：leader 回的是新的 task 行。状态没回到 ready 就是协议/旧版
    # 节点没按预期清，宁可当场报错，也不能让「Git ready、store 还是 done」静默过关。
    row = (out or {}).get("task") or {}
    if str(row.get("state") or "") != "ready":
        raise HiveError(
            f"{tid} store 侧清理后状态仍是 {row.get('state')!r}（应为 ready）；"
            f"leader 可能是不识别 clear_result 的旧版节点，请升级后再重开")
    return out


def store_reopen_rollback(tid: str, old_state: str) -> dict | None:
    """reopen 在 Git 侧失败时的补偿：把 store 退回重开前的终态。

    只是把状态写回 done/closed 让闸门继续生效；被清掉的结果内容不会恢复
    （原文本仍在 Git 的 res/<tid> 历史里）。调用方应把两侧状态一起报给用户。
    """
    return store_call("close", {"task": tid, "done": old_state == "done",
                                "note": f"reopen {tid} 在 Git 侧失败，回滚"})


# --------------------------------------------------------------------------- #
# verify 执行：Windows 上给 POSIX 惯用法垫一层（hive_compat.py）
# --------------------------------------------------------------------------- #

_CMD_SPECIAL = "|&<>^"


def _cmd_dq_mask(cmd: str) -> list[bool]:
    """标出每个字符是否落在双引号区域内（cmd 里 `"` 才是引号，`'` 只是普通字符）。"""
    mask = [False] * len(cmd)
    dq = False
    for idx, ch in enumerate(cmd):
        mask[idx] = dq
        if ch == '"':
            dq = not dq
    return mask


def _requote_span(inner: str):
    """把单引号片段的内容换成 cmd 能懂的双引号写法；不该换/换不了时返回 None。

    三种情况：
      1. 内容里没有空格也没有 cmd 元字符 —— 原样不动（单引号在 cmd 里等价于裸字符）；
      2. 内容里没有双引号 —— 直接裹双引号，空格与 `|&<>^` 一起被保护；
      3. 内容里有双引号 —— 把内层 `"` 转义成 `\\"` 再裹双引号 **仅当** 没有 cmd 元字符：
         cmd 自己不认 `\\`，它会按「见 `"` 就翻转」的方式算一遍引号，
         `"a \\"b\\""` 在 cmd 眼里是「开了又关、关了又开」，只要片段里没有
         `|&<>^` 就无害，真正解析参数的是 git.exe 自己的 CRT，它认 `\\"`。
         若同时含 `"` 和 `|&<>^`，翻转后的元字符会暴露成管道/重定向 —— 做不到既保语义
         又让 cmd 不劈，只能原样交给 shell 让它报错（与本函数的历史行为一致）。
    """
    needs = any(ch.isspace() for ch in inner) or any(ch in _CMD_SPECIAL for ch in inner)
    if not needs:
        return None
    if '"' not in inner:
        return f'"{inner}"'
    if any(ch in _CMD_SPECIAL for ch in inner):
        return None
    return '"' + inner.replace('"', '\\"') + '"'


def _win_single_quote_fix(cmd: str) -> str:
    """把「cmd 保护不了的 POSIX 单引号片段」换成双引号（仅 Windows 生效时调用）。

    起因两次事故：
      - T-0225：`git grep -qE 'v4|v7' -- CHANGELOG.md`，`|` 被 cmd 当管道劈开，
        报「'v7'' 不是内部或外部命令」，exit 255。
      - T-0228：`git grep -q 'version = "0.4.1"' -- pyproject.toml`，单引号不被剥，
        空格把参数切成 `'version` / `=` / `0.4.1'`，git 报
        `fatal: unable to resolve revision: =`，exit 128。

    两条合起来说明：cmd 下「单引号 + 空格」和「单引号 + 元字符」是同一类病，
    都得换成双引号；内层双引号则按 :func:`_requote_span` 的口径转义。

    逐字符扫描而不是正则：`'x' && 'y|z'` 这种一段命令里两组单引号，
    用正则会从第一个 `'` 一路吃到最后一个 `'`（把闭合引号当开引号），
    结果把 `&&` 也包进去，整条命令被改坏。
    双引号区域内的 `'`（`git grep -q "don't" -- f`）当普通字符跳过，不参与配对。
    """
    out: list[str] = []
    mask = _cmd_dq_mask(cmd)
    i, n = 0, len(cmd)
    while i < n:
        if cmd[i] != "'" or mask[i]:
            out.append(cmd[i])
            i += 1
            continue
        j = cmd.find("'", i + 1)
        while j != -1 and mask[j]:      # 闭合引号落在双引号区域里：不是闭合引号
            j = cmd.find("'", j + 1)
        if j == -1:            # 落单的引号：原样收尾
            out.append(cmd[i:])
            break
        fixed = _requote_span(cmd[i + 1:j])
        out.append(fixed if fixed is not None else cmd[i:j + 1])
        i = j + 1
    return "".join(out)


def verify_command(cmd: str) -> str:
    """返回真正要执行的命令行：Windows 上把 `true` / `test -f` 转成等价判断。

    只在 `hive_compat.should_wrap` 认得时才改写（未知写法原样交给 shell），
    且在非 Windows 上永远原样返回——FreeBSD/Linux 的口径一个字节都不动。
    需要关掉（怀疑垫片干扰）：`HIVE_COMPAT=0`。
    """
    text = str(cmd or "")
    if str(os.environ.get("HIVE_COMPAT", "1")).lower() in ("0", "false", "no", "off"):
        return text
    try:
        import hive_compat
    except ImportError:
        return text
    # 垫片认得的写法（`test -f` / 比较 / `true`）会被整条包进
    # `python hive_compat.py run "<原文>"`，空格与元字符由外层双引号保护，
    # 不必再转单引号——先转反而会让 `test -f 'v4|v7'` 变成
    # `run 'test -f "v4|v7"'`，cmd 剥掉内层双引号后 `|` 暴露成管道（T-0228 复查发现）。
    if hive_compat.should_wrap(text):
        return hive_compat.rewrite(text)
    # Windows 专有：单引号不保护空格 / `|` / `&`，把这类片段换成双引号再交给 shell。
    if os.name == "nt":
        text = _win_single_quote_fix(text)
    return text


# 后台 verify 的 Python 解释器解析（T-0498 后台 verify 环境假红）
#
# 后台 detached job（MCP 异步 submit）继承的是 hive 服务进程的环境：PATH 里
# 没有交互 shell 的 WorkBuddy bin 目录，verify 命令里的裸 `python` 在 cmd.exe
# 下会解析到 WindowsApps 存根；同一命令在交互 shell 里却全绿（T-0498 现场：
# 同步 15/13/7 passed，异步 .light driver 子进程 AttributeError 且诊断未落盘）。
# 启动后台 job 用的已是 sys.executable 全路径，但它执行的 verify 子命令仍是裸
# python，所以在这里把「作为解释器」的裸 python/python3 换成 sys.executable。
# 字符类里 '-' 放末尾，避免被当成范围符（否则 \ 与 : 之间被误解析出 bad escape）
_VERIFY_PY_NOTOKEN = r'[\w./\\-]'
_VERIFY_PY_RX = re.compile(
    rf'(?<!{_VERIFY_PY_NOTOKEN})(python3?)(?!{_VERIFY_PY_NOTOKEN})')
# 环境变量赋值项：PYTHONPATH=src / LIGHT_MERGE=/x 等（值里不含空白与命令分隔符）
_VERIFY_ASSIGN_RX = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]*')


def _verify_py_is_cmd_pos(text: str, start: int) -> bool:
    """``start`` 处的 python token 是不是「命令位」（可执行解释器）而非参数值。

    命令位 = 行首 / `&&`、`;`、`|` 之后 / 前面全是 VAR=value 赋值项。
    `python -m pytest -k python` 末尾那个 python 前面是 `-k `，不算命令位，
    不会被误换；`reference/python/minilog.py` 这类路径连 token 都匹配不上。
    """
    pre = text[:start].rstrip()
    if not pre:
        return True
    if pre.endswith(("&&", ";", "|")):
        return True
    parts = pre.split()
    return bool(parts) and all(_VERIFY_ASSIGN_RX.fullmatch(p) for p in parts)


def verify_python_exe(cmd: str, exe: str, *, is_nt: bool | None = None) -> str:
    """Windows 上把 verify 命令里「命令位」的裸 python/python3 换成 ``exe`` 全路径。

    只换命令位的独立 token——参数值（`-k python`）、路径形态
    （`C:\\Python314\\python.exe`、`reference/python/minilog.py`）都不动。
    非 Windows 原样返回，FreeBSD/Linux 的 verify 口径一个字节都不变。
    """
    if is_nt is None:
        is_nt = os.name == "nt"
    if not is_nt:
        return str(cmd or "")
    text = str(cmd or "")
    quoted = f'"{exe}"'  # 总是加引号：Windows 路径可能含空格（用户名带空格）
    # 用 lambda 而非字符串作 repl：Windows 路径里的反斜杠（C:\WorkBuddy\bin\...）
    # 会被 re.sub 的模板解析器当转义序列（\b/\W）直接抛 PatternError。
    return _VERIFY_PY_RX.sub(
        lambda m: quoted if _verify_py_is_cmd_pos(text, m.start()) else m.group(0),
        text)


def verify_env(*, is_nt: bool | None = None) -> dict:
    """后台 verify 的稳定编码环境；非 Windows 返回空 dict（不注入）。"""
    if is_nt is None:
        is_nt = os.name == "nt"
    if not is_nt:
        return {}
    return {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONLEGACYWINDOWSSTDIO": "1",
    }


def run_verify(cmd: str, cwd, timeout: int = 1800):
    """跑一条 verify 命令，返回 subprocess.CompletedProcess（stdout/stderr 都在）。

    与直接 `run(cmd, shell=True)` 的差别：多经过 :func:`verify_command` 的
    Windows 垫片，以及 :func:`verify_python_exe` 的解释器解析/编码环境注入
    （根治后台 detached job PATH 与交互 shell 不一致导致的裸 python 假红）。
    """
    # 先解析卡面原文里的裸 python（不碰 verify_command/compat 之后生成的全路径
    # 解释器），再过 Windows 垫片；compat 若再包一层，它自己已用 sys.executable。
    text = verify_python_exe(cmd, sys.executable)
    text = verify_command(text)
    extra_env = verify_env()
    env = None
    if extra_env:
        env = os.environ.copy()
        env.update(extra_env)
    return run(text, cwd=cwd, check=False, shell=True, timeout=timeout, env=env)


# --------------------------------------------------------------------------- #
# verify 「环境性假红」识别（T-0342 / T-0344 的教训，2026-11-13）
#
# 最近两张卡都栽在同一个坑：判据在执行的这台机器上根本跑不起来，结果却和
# 「产物不合格」长得一模一样 —— 都只记一句 `verify 未通过`：
#   * T-0342：Windows worktree 里 `bench.py:29 import resource`（POSIX-only）
#     → ModuleNotFoundError rc=1，吞吐判定一次都没跑到；
#   * T-0344：本机缺 torch，测试模块级 importorskip 让 pytest 收集为空
#     → `found no collectors` rc=4，两条用例一条都没执行。
# 人工只能在卡面附注里解释，看板上仍是 `done + failed` 的矛盾态。
#
# 这里做**标注，不做判绿**：识别出来的失败照样是 failed、照样挡 land，
# 只是把「环境跑不动」和「产物真失败」分开记账，并给出可操作的复跑建议。
# 拿不准的一律不标（宁可仍是普通 failed，绝不偷偷放松判据）。
# --------------------------------------------------------------------------- #

PLATFORM_ONLY_MODULES = frozenset({
    "resource", "fcntl", "pwd", "grp", "termios", "pty", "syslog", "posix",
    "msvcrt", "winreg", "_winapi", "winsound",
})

_NO_COLLECT_TOKENS = (
    "no tests collected", "collected 0 items", "no tests ran",
    "found no collectors", "no collector", "error collecting",
    "errors during collection", "importorskip", "skipped due to missing",
)

_CMD_MISSING_TOKENS = (
    "command not found", "not recognized as an internal or external command",
    "不是内部或外部命令", "找不到解释器", "找不到 bash", "找不到 python",
    "hive_compat: 找不到",
)

_ENV_HINT = ("请到具备该依赖/平台的目标机复跑，或用人工 submit 提交目标机实测证据；"
             "本结果仍按 failed 归档、仍挡 land，绝不自动判绿。卡面可写 "
             "verify_requires 让派单避开显式声明缺该能力的机器。")

_MODULE_NOT_FOUND_RX = re.compile(
    r"(?:modulenotfounderror|importerror)[^\n]*?no module named ['\"]([^'\"]+)['\"]")
# pytest 真跑出了断言失败时，绝不标成环境假红（这是产物问题的强信号）
_REAL_FAILURE_RX = re.compile(r"\b\d+ failed\b|assertionerror|\bfailed tests?/")


def _verify_output_text(tail) -> str:
    if isinstance(tail, (list, tuple)):
        return "\n".join(str(x) for x in tail)
    return str(tail or "")


def classify_verify_failure(cmd: str, code, tail) -> dict | None:
    """一条失败的 verify 是不是「这台机器跑不动」；不是就返回 None。

    纯函数，不碰进程/文件，方便对**历史结果**回溯判读。返回值只用于标注与提示，
    调用方必须保持原来的 failed 判定，不允许据此把结果改成 done。
    """
    try:
        rc = int(code)
    except (TypeError, ValueError):
        return None
    if rc == 0 or not tail:
        return None
    text = _verify_output_text(tail)
    low = text.lower()
    command = str(cmd or "").lower()
    if _REAL_FAILURE_RX.search(low):
        return None

    kind = reason = ""
    if ("pytest" in command and rc in (2, 3, 4, 5)
            and any(t in low for t in _NO_COLLECT_TOKENS)):
        kind = "no_tests_collected"
        reason = (f"pytest 收集阶段就结束了（rc={rc}），没有收集到任何用例；"
                  "常见原因是依赖缺失触发 importorskip / 收集期 ImportError，"
                  "不等于测试失败")
    else:
        m = _MODULE_NOT_FOUND_RX.search(low)
        if m:
            module = m.group(1).split(".")[0]
            if module in PLATFORM_ONLY_MODULES:
                kind = "platform_module"
                reason = (f"判据依赖平台专有模块 {module!r}，"
                          "本机系统执行不了（POSIX/Windows 口径不一致）")
            else:
                kind = "missing_dependency"
                reason = (f"本机缺少模块 {module!r}（疑似环境缺依赖，"
                          "也可能是产物漏了实现，需人工确认）")
        elif any(t in low for t in _CMD_MISSING_TOKENS):
            kind = "command_missing"
            reason = "判据要调用的命令/解释器在本机不存在（平台 PATH 口径不一致）"
    if not kind:
        return None
    return {"kind": kind, "reason": reason, "hint": _ENV_HINT,
            "cmd": str(cmd or ""), "code": rc}


def verify_entry(cmd: str, p) -> dict:
    """把一次 verify 执行收进结果 JSON；额外挂上环境性失败标注（若有）。

    `tail` 仍只留最后 5 行（老格式不变），但分类用**完整输出**判读 ——
    关键报错可能在 traceback 中间，只留尾部会漏判。
    """
    out = f"{getattr(p, 'stdout', '') or ''}{getattr(p, 'stderr', '') or ''}"
    entry = {"cmd": cmd, "code": p.returncode,
             "tail": out.strip().splitlines()[-5:]}
    env = classify_verify_failure(cmd, p.returncode, out)
    if env:
        entry["env_error"] = {"kind": env["kind"], "reason": env["reason"]}
    return entry


# --------------------------------------------------------------------------- #
# 异步提交 job 状态（T-0492）
#
# MCP `hive_submit` 过去把 verify（单条上限 1800s）整段跑在 handler 里，
# stdio 单线程服务被占住，客户端超时报 `invalid raw MCP result`，分支已推、
# 结果却没落。这里为「同步段 commit/push + 后台 verify」提供状态文件与锁。
# --------------------------------------------------------------------------- #

SUBMIT_JOB_ACTIVE = ("pushing", "verifying", "writing")
_PID_STILL_ACTIVE = 259


def verify_timeout_seconds() -> int:
    """verify 单条上限；测试可用 HIVE_VERIFY_TIMEOUT 调小。"""
    raw = os.environ.get("HIVE_VERIFY_TIMEOUT", "").strip()
    if raw:
        try:
            return max(1, int(float(raw)))
        except ValueError:
            pass
    return 1800


def submit_job_root(agent: str) -> Path:
    """job 状态根：设了 HIVE_STATE 就用它，否则 ~/.hive/agents/<agent>。"""
    state_root = Path(os.environ.get("HIVE_STATE")
                      or DEFAULT_STATE / "agents" / agent).expanduser()
    return Path(state_root) / "jobs"


def submit_job_path(agent: str, tid: str) -> Path:
    return submit_job_root(agent) / f"{tid}.json"


def submit_job_log_path(agent: str, tid: str) -> Path:
    return submit_job_root(agent) / f"{tid}.log"


def submit_job_lock_path(agent: str, tid: str) -> Path:
    return submit_job_root(agent) / f"{tid}.lock"


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def read_submit_job(agent: str, tid: str) -> dict | None:
    try:
        data = json.loads(submit_job_path(agent, tid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_submit_job(job: dict) -> Path:
    tid, agent = str(job["task"]), str(job["agent"])
    path = submit_job_path(agent, tid)
    _atomic_write_json(path, job)
    return path


def update_submit_job(agent: str, tid: str, **fields) -> dict | None:
    job = read_submit_job(agent, tid)
    if job is None:
        return None
    job.update(fields)
    job["updated"] = iso()
    _atomic_write_json(submit_job_path(agent, tid), job)
    return job


def pid_alive(pid: int) -> bool:
    """跨平台判 pid 是否还活着。

    Windows 上 `os.kill(pid, 0)` 会走 TerminateProcess，**绝不能**用来探活。
    """
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == _PID_STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def submit_job_status(agent: str, tid: str,
                      has_result: bool = False) -> dict | None:
    """读 job 状态；pid 已死且没有结果时标成 lost（不伪造结果）。"""
    job = read_submit_job(agent, tid)
    if not job:
        return None
    if job.get("phase") in SUBMIT_JOB_ACTIVE:
        pid = int(job.get("pid") or 0)
        if pid and not pid_alive(pid) and not has_result:
            job.update({"phase": "lost",
                        "error": "后台 verify 进程已不在了（未留下结果）"})
            job["updated"] = iso()
            _atomic_write_json(submit_job_path(agent, tid), job)
    return job


def submit_job_tail(agent: str, tid: str, lines: int = 20) -> list[str]:
    try:
        text = submit_job_log_path(agent, tid).read_text(encoding="utf-8",
                                                        errors="replace")
    except OSError:
        return []
    return text.strip().splitlines()[-lines:]


def _read_lock_pid(lock: Path) -> int:
    try:
        return int(lock.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def acquire_submit_job_lock(tid: str, job_dir: Path) -> Path:
    """拿 tid 的提交锁；锁被活进程占着就抛 HiveError。

    用 O_EXCL 建文件 + pid 探活，不用 fcntl/msvcrt：Windows 与 FreeBSD 同一套。
    """
    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    lock = job_dir / f"{tid}.lock"
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            return lock
        except FileExistsError:
            holder = _read_lock_pid(lock)
            if holder and pid_alive(holder):
                raise HiveError(f"{tid} 已有后台提交在跑（pid={holder}）")
            try:
                lock.unlink()
            except OSError as e:
                raise HiveError(f"{tid} 提交锁无法清理: {e}") from e
    raise HiveError(f"{tid} 提交锁获取失败")


def refresh_submit_job_lock(tid: str, job_dir: Path) -> None:
    """后台 job 启动后把锁里的 holder 换成自己，父进程死了也不会被误接管。"""
    lock = Path(job_dir) / f"{tid}.lock"
    tmp = lock.with_name(lock.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(str(os.getpid()), encoding="ascii")
        os.replace(tmp, lock)
    except OSError:
        pass


def release_submit_job_lock(tid: str, job_dir: Path, force: bool = False) -> None:
    """释放提交锁。

    `force=True` 给后台 job 自己用：job 是这张卡当前唯一的提交者，结束时必须
    把锁清掉——否则 holder 是还活着的 MCP 父进程，下一次 submit 会被误判成
    「已有后台提交在跑」而永远提交不了。
    """
    lock = Path(job_dir) / f"{tid}.lock"
    holder = _read_lock_pid(lock)
    if not force and holder and holder != os.getpid() and pid_alive(holder):
        return
    try:
        lock.unlink()
    except OSError:
        pass


def result_failure_kind(res: dict) -> dict | None:
    """判读一份结果的失败性质：新结果读标注，老结果按 verify 输出回溯。

    历史卡（T-0342 / T-0344 等）没有 `failure_kind` 字段，靠这里从
    `verify[].tail` 反推，不用回写任何历史数据就能在看板/体检里显形。
    """
    if not isinstance(res, dict) or not res.get("status") \
            or res.get("status") == "done":
        return None
    bad = [v for v in (res.get("verify") or [])
           if isinstance(v, dict) and v.get("code")]
    if not bad:
        return None
    items = []
    for v in bad:
        env = v.get("env_error") or classify_verify_failure(
            v.get("cmd"), v.get("code"), v.get("tail"))
        if env:
            # env_error 由 verify_entry() 产出时只带 {kind, reason}，没有
            # cmd/code；而 classify_verify_failure() 产出的那份是带 cmd/code 的。
            # 原先硬取 env["cmd"] 会在「verify 失败且被判为环境性假红」时抛
            # KeyError: 'cmd'，让 cmd_submit 在写 res/<tid> 之前中断
            # （分支推上去了、结果文件却写不出来）。
            # 故两处来源都兼容：env 里没有就退回 verify 条目自身的 cmd/code，
            # 仍然没有则为 None —— 标注字段不全不该阻断产结果。
            items.append({"cmd": env.get("cmd", v.get("cmd")),
                          "code": env.get("code", v.get("code")),
                          "kind": env["kind"], "reason": env["reason"]})
    if not items:
        return None
    all_env = len(items) == len(bad)
    return {"kind": str(res.get("failure_kind") or
                        ("environment" if all_env else "mixed")),
            "items": items, "all_environment": all_env, "hint": _ENV_HINT}


def annotate_result_failure(result: dict) -> dict:
    """产结果时把失败性质写进 JSON（只加字段，不改 status / error 判定）。"""
    fk = result_failure_kind(result)
    if fk:
        result["failure_kind"] = fk["kind"]
        result["verify_env_errors"] = fk["items"]
    return result


def verify_failure_message(verify: list, default: str = "verify 未通过") -> str:
    """失败原因文案：环境性假红要点名，别再笼统写「verify 未通过」。"""
    fk = result_failure_kind({"status": "failed", "verify": verify or []})
    if not fk or not fk["all_environment"]:
        return default
    reasons = "；".join(dict.fromkeys(i["reason"] for i in fk["items"]))
    return (f"{default}（疑似环境/平台不可执行，非产物判据失败）：{reasons}。"
            + _ENV_HINT)


def verify_requires_lack(agent: dict, card: dict) -> set[str]:
    """派单层的能力软过滤出口：机器显式声明缺的判据环境。

    T-0343 在 `hive_compat` 里写好的能力过滤一直只有测试在调、生产没接线，
    于是「本机缺 torch」的机器照样领到需要 torch 的判据卡（T-0344）。
    这里只做**显式否定**匹配，没声明的机器照旧派单，零回归。
    """
    try:
        import hive_compat
        return hive_compat.missing_declared_capabilities(agent, card)
    except (ImportError, AttributeError):
        return set()


# --------------------------------------------------------------------------- #
# 机器硬条件（T-0600）：只做字段解析与只读展示
#
# 大模型训练类任务的结果物只在训练那台机器上，别的机器领走要么报「没有相关
# 文件」、要么花几小时拉取。第一步不是拦领取（那是 T-0601），而是先让「机器
# 条件」成为可写、可解析、可展示、可校验的一等字段：
#   * 卡面 machine_requirements（列表，复用 parse_card_text 既有分支）；
#   * `task list --json` 的 machine / machine_text；
#   * `hive prompt` 的「机器条件」段；
#   * `hive doctor` 的语法体检。
# 没有该字段的卡：以上四条全部不产生任何新增输出（逐字节一致）。
# --------------------------------------------------------------------------- #

def machine_requirements_of(card: dict) -> dict:
    """卡面 `machine_requirements` → 解析后的 dict；没有或写坏了都返回 `{}`。

    宽松解析是刻意的：`task list` 不能因为一张坏卡就整条命令崩掉，
    严格校验归 `hive doctor`（它会连卡号带原文一起报）。
    """
    if hive_machine is None:
        return {}
    raw = (card or {}).get("machine_requirements")
    if not raw:
        return {}
    return hive_machine.try_parse_requirements(raw)


def machine_text_of(card: dict) -> str:
    """机器条件的一句话人话；无字段返回 `""`（调用方据此整段省略）。"""
    req = machine_requirements_of(card)
    if not req or hive_machine is None:
        return ""
    return hive_machine.describe_requirements(req)


def render_machine_block(card: dict) -> str:
    """`hive prompt` 里的「机器条件」段（含结尾空行）；无字段返回 `""`。

    解析失败时仍然把原始条目列出来 —— 坏卡至少要让接卡的 agent 看见出题人
    写了什么，而不是整段消失。
    """
    raw = (card or {}).get("machine_requirements")
    if not raw or hive_machine is None:
        return ""
    items = [str(x).strip() for x in ([raw] if isinstance(raw, str) else raw)]
    items = [x for x in items if x]
    if not items:
        return ""
    head = machine_text_of(card)
    lines = [f"机器条件：{head}" if head else "机器条件："]
    lines += [f"  - {x}" for x in items]
    return "\n".join(lines) + "\n\n"


# --------------------------------------------------------------------------- #
# 本机产物归属（T-0602）：`artifacts_on` 的展示、CLI 折字段与误领退出
#
# 判定本身在 hive_machine.check_requirements（T-0601 已接进 claim 预检与派单），
# 这里只补三件判定表达不了的事：
#   1. 派发指令顶部的醒目提示（接卡前就知道「结果物不在这台机器」）；
#   2. `task new --local-artifacts` 一次性折出三个字段；
#   3. `--force` 接走本机产物卡时的二次确认文案。
# --------------------------------------------------------------------------- #

def artifacts_on_of(card: dict) -> str:
    """卡面 `artifacts_on` 指定的机器名；没有（或写坏）返回 `""`。

    只取机器名，不保留运算符：`artifacts_on=fb98-dsh` 与裸值 `fb98-dsh`
    在展示与提示里是同一件事。
    """
    req = machine_requirements_of(card)
    value = str(req.get("artifacts_on") or "").strip()
    for op in ("!=", ">=", "="):
        if value.startswith(op):
            return value[len(op):].strip()
    return value


def render_artifact_warning(card: dict) -> str:
    """`hive prompt` 顶部那句醒目提示；不是本机产物卡返回 `""`。

    放在最前面而不是「机器条件」段里：接卡的 agent 往往只看头两行，
    等翻到契约才看到「产物在别的机器」就已经建好 worktree 了。
    """
    who = artifacts_on_of(card)
    if not who:
        return ""
    return (f"⚠ **本卡结果物只存在于 {who}，其他机器领取将无法验收。**\n\n")


def local_artifacts_card_fields(agent: str, manual: bool = True) -> dict:
    """`task new --local-artifacts <agent>` 折算出的卡面字段（纯函数）。

    三件事一次补齐，不让出题人手工拼：`storage=local_only`、`artifacts_on=<agent>`、
    `manual: true`（`--no-manual` 时置 False）。`hive_machine` 缺失时抛
    `HiveError`，与 `--machine` 同一口径：建卡阶段就该报错。
    """
    if hive_machine is None:
        raise HiveError("缺少 hive_machine.py：把它拷到 hive.py 同目录再试")
    try:
        entries = hive_machine.local_artifacts_flags(agent)
    except hive_machine.MachineError as e:
        raise HiveError(str(e)) from e
    return {"machine_requirements": entries, "manual": bool(manual)}


def artifact_force_notice(card: dict, agent: str) -> str:
    """`--force` 接走本机产物卡之前必须打印的风险文案（纯函数，可断言）。

    这段文字同时承担「二次确认」的说明责任：调用方必须先打印它，再要求
    `--yes`；只有两个条件都满足才允许继续 claim。
    """
    tid = str(card.get("id") or "?")
    who = artifacts_on_of(card) or "另一台机器"
    return (
        f"⚠ 风险：{tid} 的结果物只存在于 {who}。\n"
        f"   {agent} 领取后，验收会找不到这些结果物，必然无法验收。\n"
        f"   这是二次确认：确认风险请再加 --yes；本次会写一条 task:{tid} 的 chat 记录。\n"
    )


def artifact_force_allowed(card: dict, agent: str, force: bool, yes: bool) -> bool:
    """`--force` 是否放行：只有 `force` + 二次确认 `yes` 同时给足才放行。

    本来就在属主机上（或卡上没有 artifacts_on）时不需要 force，直接放行。
    """
    who = artifacts_on_of(card)
    if not who or who.lower() == str(agent or "").strip().lower():
        return True
    return bool(force) and bool(yes)


def chat_artifact_force(tid: str, agent: str, who: str) -> None:
    """`--force` 接走本机产物卡时留痕（谁、为什么能接、产物在哪）。"""
    text = (f"{agent} 用 --force 接走本卡（artifacts_on={who}）："
            f"风险已确认，验收可能找不到结果物")
    try:
        code, _data = chat_cluster_post(text, f"task:{tid}", "note", agent)
        if code != 200:
            log(f"{tid} chat 记录没发出去（HTTP {code}），卡面仍保留 force 记录")
    except Exception as exc:  # noqa: BLE001
        log(f"{tid} chat 记录没发出去（{type(exc).__name__}: {exc}），卡面仍保留 force 记录")


def chat_artifact_bounce(tid: str, actor: str, reason: str, who: str = "") -> None:
    """误领退出 / force 接走时在 `task:<tid>` 频道留一条记录。

    best-effort：集群没起时只告警 —— 退出本身不能因为「留言发不出去」而失败；
    卡面备注仍然会把原因写进审计历史（见 cmd_bounce）。
    """
    text = (f"{actor} 误领退出（bounce）：{reason}"
            + (f"；本卡结果物只在 {who}" if who else ""))
    try:
        code, _data = chat_cluster_post(text, f"task:{tid}", "note", actor)
        if code != 200:
            log(f"{tid} chat 记录没发出去（HTTP {code}），卡面备注仍保留原因")
    except Exception as exc:  # noqa: BLE001 —— 留言是增强，不能拖累退出
        log(f"{tid} chat 记录没发出去（{type(exc).__name__}: {exc}），卡面备注仍保留原因")


# --------------------------------------------------------------------------- #
# 机器硬条件的**拦截**层（T-0601）
#
# T-0600 只把条件写进了卡面。真正造成损失的是「领取发生在校验之前」：
# worker 抢卡 = `git push claim/<tid>`，push 成功即归属，此时已经 checkout /
# 建 worktree / `sync_main`；大文件仓一旦 fetch，网络和磁盘就已经付出去了，
# 事后再 release 也收不回。
#
# 所以这一层要把不合格的机器拦在**锁之前**，并在锁上加一道复核：
#   1. `machine_preflight(card, agent)`：锁前预检，worker 主循环真正发起 claim
#      之前调用。不满足 → 跳过该卡，**不 push claim、不建 worktree、
#      不 sync_main 代码仓、不写任何远端分支**；
#   2. `pending_matcher` 的 machine 维度：总控硬过滤，不满足的 agent 直接
#      不进候选集（不是降权）；
#   3. `hive_store` 的 `machine_digest` 复核：锁上那一道，见 hive_store.py。
#
# 红线（逐条对得上卡面）：
#   * 机器不合格 ≠ 卡有问题：**不得**因此把卡标 blocked/failed/shelved；
#   * 预检失败时不得产生任何远端副作用（claim/res/status 分支、worktree、fetch）；
#   * 没有 `machine_requirements` 的卡，领取行为与今天完全一致；
#   * 不得用预检替代 claim 原子性：push 仍是最终锁。
# --------------------------------------------------------------------------- #

# 开关：`HIVE_MACHINE_PREFLIGHT=0` 临时只保留总控过滤（排障用），默认开启。
MACHINE_PREFLIGHT_ENV = "HIVE_MACHINE_PREFLIGHT"

# 跳过记录落盘位置（相对于本机 hive 状态根）。选 JSONL 而不是 status 通道，
# 理由：跳过是**本机**事实（「这台机器领不了」），不该推到共享的 status/<tid>
# 分支上冒充任务进度；JSONL 追加写、不会因为并发丢记录、出问题时人直接 tail。
SKIP_LOG_ENV = "HIVE_MACHINE_SKIP_LOG"
SKIP_LOG_NAME = "skip.jsonl"


def machine_preflight_enabled() -> bool:
    """预检开关（默认开）。`0/false/no/off` 关闭。"""
    raw = str(os.environ.get(MACHINE_PREFLIGHT_ENV, "")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def machine_skip_log_path() -> Path:
    """跳过记录文件路径（`HIVE_MACHINE_SKIP_LOG` 可覆盖，测试/多实例隔离用）。"""
    env = (os.environ.get(SKIP_LOG_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_STATE / SKIP_LOG_NAME


def machine_preflight(card: dict, agent: dict) -> tuple[bool, list[str]]:
    """**锁前**预检：这张卡这台机器能不能领 → `(ok, reasons)`。

    纯读、零副作用：只读卡面字段与 agent 配置，不 fetch、不 push、不建目录。
    没有 `machine_requirements` 的卡恒 `(True, [])` —— 老卡行为逐字不变。

    开关关掉（`HIVE_MACHINE_PREFLIGHT=0`）时同样恒 `(True, [])`：那时只剩
    总控过滤（`pending_matcher` 的 machine 维度）在工作，正是排障想要的样子。
    """
    if not machine_preflight_enabled() or hive_machine is None:
        return True, []
    req = machine_requirements_of(card)
    if not req:
        return True, []
    try:
        return hive_machine.check_requirements(agent or {}, req)
    except Exception as exc:  # noqa: BLE001 —— 预检自身坏了不许冒充「机器不合格」
        log(f"{card.get('id') or '?'} 机器预检异常（按放行处理）: "
            f"{type(exc).__name__}: {exc}")
        return True, []


def machine_skip_record(tid: str, reasons, agent: str = "",
                        at: str | None = None) -> dict:
    """一条 skip 记录的规范形状（`tid / reasons / at`，外加归因用的 agent/host）。"""
    return {
        "tid": str(tid or ""),
        "reasons": [str(r) for r in (reasons or []) if str(r).strip()],
        "at": at or iso(),
        "agent": str(agent or ""),
        "host": current_host(),
    }


def record_machine_skip(tid: str, reasons, agent: str = "") -> dict | None:
    """把一次「机器不合格所以跳过」追加进 `~/.hive/skip.jsonl`。

    best-effort：写不进去只 log，绝不让跳过记录本身变成领取失败的原因
    （磁盘满 / 只读 home 都不该让 worker 停下来）。
    """
    rec = machine_skip_record(tid, reasons, agent=agent)
    path = machine_skip_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        log(f"{tid} 机器预检跳过记录写不进去（忽略）: {exc}")
        return None
    return rec


def read_machine_skips(limit: int = 0, today_only: bool = False) -> list[dict]:
    """读回跳过记录（`hive stats` 的 machine_skip 计数用）。

    坏行直接跳过：这是**统计**通道，不该因为一行残破的 JSON 让 stats 崩掉。
    `today_only` 按本机时区的日期过滤（`at` 是带时区的 ISO 串）。
    """
    path = machine_skip_log_path()
    if not path.exists():
        return []
    today = now().date().isoformat()
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if today_only and not str(rec.get("at") or "").startswith(today):
                continue
            out.append(rec)
    except OSError:
        return []
    if limit and limit > 0:
        return out[-int(limit):]
    return out


def machine_status_of(card: dict, agent: dict) -> tuple[bool, list[str]]:
    """对**当前 agent** 的机器可领性，供 `task list` / `status` / `agent show`。

    与 `machine_preflight` 的区别：**不看开关**。开关只影响「领不领」，
    展示要如实反映卡与机器的关系，否则排障时看到 `machine_ok=true` 反而误导。
    """
    if hive_machine is None:
        return True, []
    req = machine_requirements_of(card)
    if not req:
        return True, []
    try:
        return hive_machine.check_requirements(agent or {}, req)
    except Exception:  # noqa: BLE001
        return True, []


def machine_gate_for_store(card: dict, agent: str, machine_digest: str = "",
                           agents: dict | None = None) -> tuple[bool, list[str]]:
    """`hive_store` 锁上复核器的实现（读 agent 配置再判，纯读）。

    `machine_digest` 与配置算出来的指纹不一致时只留 warn、以**配置**为准：
    配置是 leader 看得见的权威声明，指纹只是 worker 的自述。
    """
    if hive_machine is None:
        return True, []
    req = machine_requirements_of(card)
    if not req:
        return True, []
    cfg = {}
    if isinstance(agents, dict) and isinstance(agents.get(agent), dict):
        cfg = agents[agent]
    if not cfg:
        log(f"{card.get('id') or '?'} 机器复核：查不到 agent {agent!r} 的声明，按放行处理")
        return True, []
    declared = str(machine_digest or "").strip()
    if declared:
        actual = hive_machine.machine_digest(cfg)
        if declared != actual:
            log(f"{card.get('id') or '?'} 机器复核：{agent} 的 machine_digest "
                f"与配置不符（{declared} != {actual}），按配置复核")
    return hive_machine.check_requirements(cfg, req)


def machine_digest_of(agent: dict) -> str:
    """agent 机器声明的稳定指纹；缺 `hive_machine` 时返回空串（旧 leader 忽略）。"""
    if hive_machine is None:
        return ""
    try:
        return hive_machine.machine_digest(agent or {})
    except Exception:  # noqa: BLE001 —— 指纹算不出来不该挡住领取
        return ""


def agent_cfg_or_empty(h: "Hive", name: str) -> dict:
    """读 agent 配置；没登记/坏 JSON 返回 `{}`（预检是只读前置检查，不该因它崩）。

    `h.agent()` 对未登记的 agent 抛 `HiveError`。预检要**早于** `Worker` 构造
    （后者会 `sync_main` 产生网络代价），所以这里必须自己容错：读不到配置时
    机器声明就是「什么都没声明」，按软口径一律放行，把「没登记」留给后面的
    `Worker` 去报真正的错误。
    """
    try:
        cfg = h.agent(name)
        return cfg if isinstance(cfg, dict) else {}
    except (HiveError, OSError, ValueError):
        return {}


def _insert_before(text: str, block: str, marker: str) -> str:
    """把 `block` 整段插到以 `marker` 开头的那一行之前（不改动任何原行）。

    找不到 marker 时退化成放在最前面：宁可位置不完美，也不能把机器条件吞掉。
    按「行首」匹配，避免标题里恰好出现「执行契约：」时插错位置。
    """
    body = block.rstrip("\n").split("\n")
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.startswith(marker):
            head = [""] if i > 0 else []
            return "\n".join(lines[:i] + head + body + [""] + lines[i:])
    return block + text


def _machine_raw_text(raw) -> str:
    """doctor 报错用的原文：把卡面原值还原成能一眼看懂的 `key=value` 串。"""
    items = [raw] if isinstance(raw, str) else list(raw or [])
    return "[" + ", ".join(str(x).strip() for x in items) + "]"


def cluster_ensure(hive_dir=None) -> bool:
    """给常驻 worker/总控用：本机没有集群就静默拉起。"""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("HIVE_TESTING"):
        return False
    if str(os.environ.get("HIVE_CLUSTER_AUTOSTART", "1")).lower() in (
            "0", "false", "no", "off"):
        return False
    try:
        import hive_cluster
        return bool(hive_cluster.ensure_background(hive_dir=hive_dir))
    except Exception:  # noqa: BLE001  集群是可选件，缺模块也不影响 worker
        return False


# git push 失败的文本里，哪些属于「值得再试一次」的暂时性错误。
# 注意 non-fast-forward 也在里面：它可能是真的被抢，也可能是本地 origin/claim
# 引用陈旧 —— 到底哪种，要 fetch 之后看 claim 分支有没有主（见 Worker.claim）。
CLAIM_TRANSIENT_TOKENS = (
    "non-fast-forward", "fetch first", "stale info", "rejected",
    "timed out", "timeout", "deadline exceeded",
    "could not resolve", "temporary failure in name resolution",
    "connection refused", "connection reset", "connection timed out",
    "network is unreachable", "no route to host",
    "remote end hung up", "the remote end hung up unexpectedly",
    "unexpected disconnect", "early eof", "rpc failed",
    "cannot lock ref", "failed to update ref",
    "ssl", "tls", "http 500", "http 502", "http 503", "http 504",
    "service unavailable", "temporarily unavailable",
)


def _claim_error_is_retryable(err: Exception) -> bool:
    if getattr(err, "timed_out", False):
        return True
    text = str(err).lower()
    return any(tok in text for tok in CLAIM_TRANSIENT_TOKENS)


def _claim_error_summary(err: Exception | None) -> str:
    if err is None:
        return "未知错误"
    text = str(err).strip()
    first = text.splitlines()[0] if text else err.__class__.__name__
    return first[:200]


def _claim_holder(info) -> str:
    """claim_info 可能返回 dict、旧格式字符串或 None；统一取 agent 名。"""
    if isinstance(info, dict):
        return str(info.get("agent") or "")
    return ""


def _cleanup_claim_artifacts(hive_dir, tid: str) -> None:
    """清掉一次失败 claim 可能留下的本地半成品（best-effort，绝不抛）。"""
    root = Path(hive_dir).expanduser() / ".hive" / "claim"
    for name in (f"{tid}.json", tid):
        p = root / name
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
            elif p.is_file() or p.is_symlink():
                p.unlink()
        except OSError:
            pass
    try:
        root.rmdir()  # 只在空目录时成功；还有别的卡的状态就不动
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 租约本地留底（fencing 的第二道防线）
#
# Git 上的 claim/<tid> 分支是权威，但它是**易失的**：gc / watchdog / 关机重启都可能
# 让一个旧 worker 在「自己以为还持有租约」的状态下醒来。把每次 claim 的 lease_id +
# fence 同步写一份到本机（~/.hive/leases/<tid>.json），带来两个能力：
#   1) 结果写入前可以拿本地记录和远端 claim 对账，不匹配就拒收（LeaseFenced）；
#   2) `hive lease` 能在断网/分支被删时回答「我上次领的是哪一版租约」。
# 文件只存本机，不进协调仓、不随 Git 同步；写入用临时文件 + os.replace 原子替换。
# --------------------------------------------------------------------------- #

def lease_dir() -> Path:
    """本地租约留底目录（HIVE_LEASE_DIR 可覆盖，测试/多实例隔离用）。"""
    env = (os.environ.get("HIVE_LEASE_DIR") or "").strip()
    return (Path(env).expanduser() if env else DEFAULT_STATE / "leases")


def _lease_path(tid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(tid or "")) or "_"
    return lease_dir() / f"{safe}.json"


def _host_label() -> str:
    return (os.uname().nodename if hasattr(os, "uname")
            else os.environ.get("COMPUTERNAME", ""))


def save_local_lease(tid: str, payload: dict) -> bool:
    """原子写本地租约留底；best-effort，失败只返回 False（绝不影响领卡）。"""
    if not tid:
        return False
    data = dict(payload or {})
    data.update({"task": tid, "host": data.get("host") or _host_label(),
                 "saved_at": iso()})
    path = _lease_path(tid)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def load_local_lease(tid: str) -> dict | None:
    try:
        data = json.loads(_lease_path(tid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_local_lease(tid: str) -> None:
    """删掉本地留底（close / 回收 / 重开后调用；目录里没有也不报错）。"""
    try:
        _lease_path(tid).unlink()
    except OSError:
        pass


def local_leases() -> dict[str, dict]:
    """列出本机所有留底，按 claimed_at 倒序（给 `hive lease list` 用）。"""
    out: dict[str, dict] = {}
    try:
        paths = sorted(lease_dir().glob("*.json"))
    except OSError:
        return out
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out[str(data.get("task") or p.stem)] = data
    return dict(sorted(out.items(),
                       key=lambda kv: str(kv[1].get("claimed_at") or ""),
                       reverse=True))


def _net_remote(args) -> str:
    """从 git 参数里猜远端，只用于超时提示（猜不出就按 origin 说）。"""
    if not args:
        return "origin"
    sub = args[0]
    if sub in ("fetch", "push", "ls-remote"):
        for a in args[1:]:
            if not a.startswith("-"):
                return a
    elif sub == "clone":
        # clone 的 URL 可能排在 --depth 1 / --branch x 这类「选项+值」后面，
        # 优先认像地址的 token，别把 1 当成远端报出去。
        for a in args[1:]:
            if a.startswith("-"):
                continue
            if ("://" in a or a.endswith(".git") or a.startswith(("/", "~"))
                    or ("@" in a and ":" in a)):
                return a
    return "origin"


def git_net(args, cwd, check=True, input=None):
    """网络类 git 操作（fetch/push/clone/ls-remote）统一入口：必带超时。

    本地 git 操作（rev-parse / show / hash-object / commit-tree / merge …）**不要**
    走这里：慢机器上大仓的本地操作也可能很慢，误杀比不设超时更糟。
    """
    timeout = net_timeout()
    with _GIT_LOCK:
        try:
            return run(["git", *args], cwd=cwd, check=check, input=input, timeout=timeout)
        except HiveError as e:
            if not getattr(e, "timed_out", False):
                raise
            remote = _net_remote(args)
            limit = f"{timeout:g}s" if timeout else "不限"
            err = HiveError(
                f"{e}\n远端: {remote} 在 {limit} 内没有响应。建议先查连通性："
                f"`git remote -v` 看地址，再 ping / curl 对应端口；确认可用后重试。"
                f"超时阈值可用环境变量 {NET_TIMEOUT_ENV} 调整（<= 0 关闭）。"
            )
            err.timed_out = True
            raise err from None


def rev_parse(cwd, ref) -> str | None:
    p = git(["rev-parse", "--verify", "-q", ref], cwd, check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def remote_branch_head(repo: Path, ref: str,
                       remote: str = "origin") -> str | None:
    """`git ls-remote <remote> refs/heads/<ref>` 取回远端 sha。

    网络失败/超时重试一次（「失败按未推送处理并重试一次」）；两次都失败按
    「远端无此分支」处理（宁严勿纵：缺检出的代价是假成功，比多报一次失败严重）。
    返回 None 表示分支不存在或无法确认。

    `remote` 可指定：交付侧要逐个核对网络远端，不能只盯着 origin（T-0320）。
    """
    last: HiveError | None = None
    for _ in range(2):
        try:
            p = git_net(["ls-remote", remote, f"refs/heads/{ref}"], repo,
                        check=False)
        except HiveError as e:  # 网络失败/超时：重试一次
            last = e
            continue
        line = (p.stdout or "").strip()
        if not line:
            return None  # 命令跑通了但没匹配：分支确实不存在
        return line.split("\t", 1)[0]
    log(f"ls-remote {remote}:{ref} 两次都失败，按未推送处理：{last}")
    return None


# 代码仓远端优先级：origin 仍是默认（历史行为），其余按此顺序再按字母序兜底。
# 为什么需要这个：不同机器上的「同一个仓」远端名并不一致 —— 主控机的 origin 是内网
# Gitea，而 Windows agent 的克隆里 origin 可能就是 gitcode，于是同一张卡的分支在两
# 边落在不同远端名下。land 早期硬编码 origin，结果分支明明推上去了、却报「代码仓
# 里没有 origin/task/<tid> 分支」（T-0238 就是这么卡住的）。
LAND_REMOTE_ORDER = ("origin", "gitcode", "github")


def code_remotes(repo: Path) -> list[str]:
    """代码仓配置的远端名，按 land 的优先级排好（origin 优先，其余字母序）。

    顺序必须稳定：land 的自动探测按这个顺序逐个找分支，日志/测试都依赖这一点。
    """
    p = git(["remote"], repo, check=False)
    names = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    head = [n for n in LAND_REMOTE_ORDER if n in names]
    return head + sorted(n for n in names if n not in head)


def network_code_remotes(repo: Path) -> list[str]:
    """代码仓里物理指向**网络地址**的远端名（排除本机路径裸仓）。

    T-0320 / T-0324 / T-0326 的共同根因：Windows 交付机把 `origin` 配成了
    本机路径裸仓（如 `g:\\github\\light`），push 成功、`ls-remote origin` 也能
    读回同一个 head，结果 JSON 于是写成 done；而主控机的 origin 是内网 Gitea，
    三个网络远端上都没有 `task/<tid>`，land 只能报「分支不存在」。
    「push 和回读用同一个别名」验证不了这个别名指向哪里，必须按 URL 分辨。

    本地路径判定：/、./、../、file://、Windows 盘符开头；其余（http(s)://、
    ssh://、git@…、git://）算网络远端。测试环境常见的单 origin 裸仓会被判为
    本地，此时返回空列表，交付行为保持旧版不变。
    """
    out: list[str] = []
    for name in code_remotes(repo):
        url = (git(["config", "--get", f"remote.{name}.url"], repo,
                   check=False).stdout or "").strip()
        if not url:
            continue
        if (url.startswith(("file://", "./", "../", "/"))
                or re.match(r"^[A-Za-z]:[\\/]", url)):
            continue
        out.append(name)
    return out


def push_task_branch(repo: Path, tid: str, head: str) -> tuple[list[str], list[str]]:
    """把 `task/<tid>` 推到 origin **和所有网络远端**，返回 (成功的网络远端, 失败明细)。

    origin 必须成功（失败抛 HiveError，由调用方判 failed）；其余网络远端尽力推，
    单个失败不阻断交付，交给 `guard_result_head` 要求「至少一个网络远端到位」。
    这样即使交付机的 origin 是本机路径，主控机也能在 Gitea/gitcode/github 上
    找到分支，不会再出现「结果 done 却合不了」的卡住。
    """
    ref = f"task/{tid}"
    nets = network_code_remotes(repo)
    targets = ["origin"] + [n for n in nets if n != "origin"]
    pushed: list[str] = []
    failed: list[str] = []
    for name in targets:
        try:
            git_net(["push", "--force", name,
                     f"{head}:refs/heads/{ref}"], repo)
            if name in nets:
                pushed.append(name)
        except HiveError as e:
            if name == "origin":
                raise
            failed.append(f"{name}: {str(e).splitlines()[0]}")
    return pushed, failed


# --------------------------------------------------------------------------- #
# 任务卡：极简 Markdown frontmatter（只支持标量与标量列表）
# --------------------------------------------------------------------------- #

def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _scalar(v: str):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    if v in ("null", "~", ""):
        return None
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v


def parse_card(path: Path):
    return parse_card_text(path.read_text(encoding="utf-8"), str(path))


def parse_card_text(text: str, source: str = "<card>"):
    """从**文本**解析卡面（T-0423：origin/main 上的卡面没有本地文件可读）。

    `source` 只用于报错定位，行为与旧的 `parse_card(path)` 逐字一致。
    """
    path = source
    if not text.startswith("---\n"):
        raise HiveError(f"{path} 缺少 frontmatter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise HiveError(f"{path} frontmatter 没有结束标记")
    head, body = text[4:end], text[end + 5:]
    data: dict = {}
    key = None    # 当前顶层键：后面的列表项或二级块都挂在它下面
    sub = None    # 二级块里的子键（`debate:` 这类块）
    for lineno, line in enumerate(head.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        # 二级块（T-0817）：`debate:` 下挂 roles / max_rounds 这种子键。
        # 只对「顶层键是空列表、或已经是 dict」生效 —— 历史卡面里 paths: 之类的
        # 标量列表项同样两空格缩进，不能混进来。
        if indent >= 2 and key and not stripped.startswith("- "):
            parent = data.get(key)
            if isinstance(parent, dict) or (isinstance(parent, list) and not parent):
                if not isinstance(parent, dict):
                    data[key] = parent = {}
                if ":" not in stripped:
                    raise HiveError(f"{path}:{lineno} 块内无法解析: {line!r}")
                k2, v2 = stripped.split(":", 1)
                k2, v2 = k2.strip(), v2.strip()
                if not v2 or v2 == "[]":
                    parent[k2], sub = [], k2
                else:
                    parent[k2], sub = _scalar(v2), None
                continue
        if indent >= 2 and stripped.startswith("- ") and isinstance(data.get(key), dict):
            if sub is None or not isinstance(data[key].get(sub), list):
                raise HiveError(f"{path}:{lineno} 块内列表项没有归属: {line!r}")
            data[key][sub].append(_unquote(stripped[2:]))
            continue
        if line.startswith("  - ") or line.startswith("- "):
            if key is None or not isinstance(data.get(key), list):
                raise HiveError(f"{path}:{lineno} 列表项没有归属: {line!r}")
            # 列表项一律按字符串处理：verify 里的 "true"/"false" 是命令，不是布尔值
            data[key].append(_unquote(line.split("- ", 1)[1]))
        elif ":" in line:
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if not v or v == "[]":
                data[k], key = [], (k if not v else None)
            else:
                data[k], key = _scalar(v), None
        else:
            raise HiveError(f"{path}:{lineno} 无法解析: {line!r}")
    return data, body


# --------------------------------------------------------------------------- #
# 结果闸门（T-0205）：head 没推上来照样记 done 的假成功必须被拦下。
# --------------------------------------------------------------------------- #

def guard_result_head(repo: Path, tid: str, head: str | None,
                      allow_empty_diff: bool, changed: list[str],
                      check_remote: bool = True) -> tuple[bool, str]:
    """结果闸门：产结果前校验「head 在远端可获取」+「零改动非正常」。

    返回 (ok, error)。ok=False 时调用方必须把结果 status 落成 failed。
    只用于会产出代码分支的路径（exec 模式）；verify-only / 纯调查卡请绕开或传
    allow_empty_diff=True。

    * 零改动：一张改代码的卡一个文件都没动 = 没干活或没提交，直接 failed
      （卡片显式声明 allow_empty_diff: true 才放行）。
    * head 未推送：`ls-remote origin refs/heads/task/<tid>` 取回的 sha 必须等于
      报告的 head；不一致或远端无分支 → failed。
    * head 为 None：本地连提交都没做成（push 失败），直接 failed。
      但 allow_empty_diff=True 时放行（纯调查/台账类卡不产出代码分支）。
    """
    if not allow_empty_diff and not changed:
        return False, ("零改动：结果没有任何 changed_files，判 failed；"
                       "若为纯调查/台账类卡请在任务卡声明 allow_empty_diff: true")
    if check_remote:
        if not head:
            if allow_empty_diff:
                return True, ""
            return False, ("head 未推送：本地没有可提交的 HEAD（push 失败），"
                           "task/<tid> 分支未推到远端")
        remote = remote_branch_head(repo, f"task/{tid}")
        if remote != head:
            return False, (f"head 未推送/不一致：本地 {head}，"
                           f"远端 {remote or '无'}")
        # 只核对 origin 是不够的：origin 可能是交付机上的本机路径裸仓。
        # 有网络远端时，至少要有一个网络远端真的拿到了这个 head，否则
        # 结果写 done、主控却合不了（T-0320 / T-0324 / T-0326 的卡住现场）。
        nets = network_code_remotes(repo)
        if nets:
            reached = [n for n in nets
                       if remote_branch_head(repo, f"task/{tid}", n) == head]
            if not reached:
                return False, (
                    f"代码分支只落在本机路径远端：网络远端 {', '.join(nets)} "
                    f"上都没有 task/{tid}（或 head 不一致）。请补推 "
                    f"git push <远端> {head}:refs/heads/task/{tid}；"
                    f"否则主控 land 必然报「分支不存在」")
    return True, ""


def result_diff_files(repo: Path, base: str, head: str) -> list[str]:
    """`git diff --name-only base...head` 列出的改动文件（三点差，取 merge-base）。

    用于 land 前核对结果记录的 `changed_files` 是否与实际分支改动数量级一致，
    防「零改动也 done」的旧结果被当成有效验收。base 不存在时返回空列表。
    """
    if not rev_parse(repo, base) or not rev_parse(repo, head):
        return []
    p = git(["diff", "--name-only", f"{base}...{head}"], repo, check=False)
    return [l for l in p.stdout.splitlines() if l.strip()]


def guard_land_self_consistency(repo: Path, tid: str, base: str,
                                result: dict, allow_empty_diff: bool,
                                check_remote: bool = True,
                                task_ref: str | None = None) -> tuple[bool, str]:
    """land 前置的结果自洽性校验（T-0205 追加证据）。

    防止「结果记的 head 与实际分支头对不上、verify 是在另一棵树上跑的」被当成
    这次交付的验收（T-0199 实例：结果 head=b8702120，远端 task/T-0199 实际是
    6bf89553，verify 的 18 passed 是在拿不到的树上跑的）。返回 (ok, error)；
    ok=False 时 land 必须拒绝合入。

    校验两条：
    1. 结果记录的 head 必须等于远端 origin/task/<tid> 的分支头（否则提示
       「结果对应的是另一棵树，请重跑验收」）；
    2. 记录的 changed_files 非空（除非 allow_empty_diff），且与
       `git diff --name-only base...origin/task/<tid>` 数量级大致一致
       （防「零改动也 done」）。
    """
    ref = task_ref or f"origin/task/{tid}"
    recorded_head = (result or {}).get("head")
    task_head = rev_parse(repo, ref)
    if check_remote and recorded_head:
        if not task_head:
            return False, (f"结果记录的 head {recorded_head} 与远端分支头 无 "
                           f"不一致：{ref} 不存在，请交付机补推 "
                           f"task/{tid} 分支后再 land")
        if task_head != recorded_head:
            # 交付后主控可能在分支上又合了一次 main 来解冲突（T-0326：
            # bf778988 的父之一才是结果里记的 bae769e4）。只要结果里的 head
            # 仍是当前分支头的祖先，就仍是同一棵树，放行；否则才是
            # 「verify 在另一棵树上跑过」的假验收。
            same_tree = git(["merge-base", "--is-ancestor",
                             recorded_head, task_head], repo,
                            check=False).returncode == 0
            if not same_tree:
                return False, (f"结果记录的 head {recorded_head} 与远端分支头 "
                               f"{task_head} 不一致：结果对应的是另一棵树，"
                               f"请重跑验收")
    recorded_changed = (result or {}).get("changed_files") or []
    if not allow_empty_diff and not recorded_changed:
        return False, ("结果 changed_files 为空（零改动），拒绝合入；"
                       "若是纯调查/台账类卡请在任务卡声明 allow_empty_diff: true")
    if recorded_changed and task_head:
        actual = result_diff_files(repo, base, ref)
        if not actual and not allow_empty_diff:
            return False, (f"远端分支相对 {base} 无任何改动，"
                           f"与结果记录的 {len(recorded_changed)} 个文件不符")
    return True, ""


# verify 强度：只检查痕迹的是 weak，真的会执行被测对象的才是 strong。
# 判断刻意保守 —— 拿不准就算 weak。混合 shell 管线按「最弱的一环」算，
# 所以 T-0101 那条 `grep && grep && pytest` 会被判成 weak（正是想要的信号）。
STRONG_TOKENS = (
    "pytest", "unittest", "npm test", "npm run test", "yarn test",
    "go test", "cargo test", "make test", "make check", "ctest",
    "tox", "nosetests", "rspec", "phpunit", "dotnet test",
)
WEAK_TOKENS = (
    "grep", "test -f", "test -d", "test -e", "[ -f", "[ -d", "[ -e",
    "which", "echo", "wc -l", "wc -c", "cat", "ls ", "head -", "tail -",
    "git log", "git diff", "git show", "find ", "stat ", "file ",
)


def _verify_strength(cmd: str) -> str:
    """一条 verify 命令是 strong（真跑测试）还是 weak（只查痕迹）。"""
    if not cmd or not str(cmd).strip():
        return "weak"
    text = str(cmd).lower()
    # 完整管线拆开，按最弱的一环算：`grep x && pytest` 里只要有一段是弱检查就算 weak
    parts = [p.strip() for p in text.replace(";", "&&").split("&&") if p.strip()]
    for part in parts:
        if any(w in part for w in WEAK_TOKENS):
            return "weak"
    if any(t in text for t in STRONG_TOKENS):
        return "strong"
    return "weak"


def _verify_verdict(verify: list, with_codes: bool = True) -> dict:
    """给一张卡的所有 verify 一个总体结论。

    `verify` 有两种形状：任务卡 frontmatter 里是**字符串列表**（还没有执行结果），
    结果 json 里是 `{cmd, code, tail}` 字典列表。这里都要能吃下。
    `with_codes=False` 时只看强弱、不看退出码（给卡面/草稿用）。
    """
    entries = []
    for v in (verify or []):
        if isinstance(v, dict):
            cmd = str(v.get("cmd") or "")
            entries.append({"cmd": cmd, "code": v.get("code"),
                            "strength": _verify_strength(cmd),
                            "env_error": v.get("env_error") or
                            classify_verify_failure(cmd, v.get("code"),
                                                    v.get("tail"))})
        else:
            cmd = str(v)
            entries.append({"cmd": cmd, "code": None,
                            "strength": _verify_strength(cmd),
                            "env_error": None})
    has_strong = any(e["strength"] == "strong" for e in entries)
    if not with_codes:
        return {"verdict": "strong" if has_strong else "weak",
                "verify": entries, "has_strong": has_strong}
    all_green = bool(entries) and all(e["code"] == 0 for e in entries)
    bad = [e for e in entries if e["code"] != 0]
    if not all_green:
        # 所有失败项都带环境签名时单独说「环境不可用」，别让人把
        # `import resource` / 收集为空当成产物没写对（T-0342 / T-0344）。
        verdict = ("env-blocked" if bad and all(e["env_error"] for e in bad)
                   else "fail")
    elif has_strong:
        verdict = "strong-pass"
    else:
        verdict = "weak-pass"
    return {"verdict": verdict, "verify": entries, "has_strong": has_strong}


# 「agent 自己承认没真验」的口供。正则而非固定词表 —— T-0101 那张卡写的是
# 「未能启动…未得到实际测试结果」，靠枚举词永远追不上措辞的变化。
CONFESS_RE = re.compile(
    r"未能(?:验证|运行|启动|测试|执行|跑)|没能(?:跑|验证|测试)|"
    r"无法(?:验证|运行|启动|测试|执行)|没(?:有)?跑(?:测试|过)?|"
    r"未(?:测试|验证|得到实际|能验证)|跑不了|没法跑|未实际运行")

def changed_files(wt: Path) -> list[str]:
    """worktree 里相对 HEAD 改动过的文件（含未跟踪的）。重命名取新名字。"""
    out = []
    # core.quotePath=false：git 默认把非 ASCII 路径转义成八进制
    # （docs/操作手册.md → "docs/\346\223\245..."），中文名文件会被误判成越界
    # -uall：默认会把「整个未跟踪目录」折叠成目录名（docs/），
    # 里面的文件就看不见了，paths 检查会漏
    p = git(["-c", "core.quotePath=false", "status", "--porcelain", "-uall"],
            wt, check=False)
    for line in p.stdout.splitlines():
        if len(line) <= 3:
            continue
        name = line[3:].strip().strip('"')
        if " -> " in name:
            name = name.split(" -> ")[-1].strip().strip('"')
        if name:
            out.append(name)
    return out


def scope_base_ref(wt: Path, base: str | None) -> str | None:
    """越界/交付口径的基线引用：**优先 `origin/<base>`**，本地分支只兜底。

    本地 main 落后 origin/main 是多机常态（别人 land 了、自己没 pull）。这时
    拿本地 main 做三点差，`merge-base(本地 main, HEAD)` 会落在更早的地方，
    上游已经 land 的提交就全被算进本卡 diff —— T-0674 现场：本地 main 停在
    `4e03802`、T-0675/T-0676 已 land 到 `d8d14fb`，提交报 11 个别人的文件越界，
    只能 pull + retry + 重建 worktree 白跑一轮。

    所以基线一律先看远端引用；远端都没有时退回本地分支，仍取不到返回 None。
    """
    if not base:
        return None
    for cand in (f"origin/{base}", base):
        if rev_parse(wt, cand):
            return cand
    return None


def fetch_scope_base(wt: Path, base: str | None) -> str:
    """越界检查前刷新一次 `origin/<base>`。返回基线来源说明，供日志使用。

    - 成功：``"origin/<base>（已 fetch）"``
    - 离线 / 没配 origin / fetch 失败：``"<本地 base>（fetch 不可用，可能误报上游文件）"``
    - 连本地都没有：``"未取到基线（只看未提交改动）"``

    关网环境用 ``HIVE_NO_FETCH=1`` 跳过网络，行为与离线一致。
    """
    if not base:
        return "未声明 base（只看未提交改动）"
    skip = (os.environ.get("HIVE_NO_FETCH") or "").strip().lower() in (
        "1", "true", "yes", "on")
    remotes = git(["remote"], wt, check=False).stdout.split() if wt.exists() else []
    fetched = False
    if not skip and "origin" in remotes:
        p = git(["fetch", "-q", "--no-tags", "origin",
                 f"+refs/heads/{base}:refs/remotes/origin/{base}"],
                wt, check=False, timeout=net_timeout())
        fetched = p.returncode == 0
    ref = scope_base_ref(wt, base)
    if ref and ref.startswith("origin/"):
        return f"{ref}（{'已 fetch' if fetched else 'fetch 跳过/失败，用缓存引用'}）"
    if ref:
        return f"{ref}（fetch 不可用，可能把上游已 land 的文件误报成越界）"
    return "未取到基线（只看未提交改动）"


def base_diff_files(wt: Path, base: str | None) -> list[str]:
    """相对 base 已提交的改动清单（三点差，自动取 merge-base）。

    基线优先 `origin/<base>`（见 :func:`scope_base_ref`）：worktree 常是
    detached HEAD，本地未必有 `main` 分支。两个都取不到时返回 []，调用方退回
    旧口径（只看未提交改动），宁可保守也不误判。
    """
    ref = scope_base_ref(wt, base)
    if not ref:
        return []
    p = git(["-c", "core.quotePath=false", "diff", "--name-only",
             f"{ref}...HEAD"], wt, check=False)
    return [l.strip() for l in p.stdout.splitlines() if l.strip()]


def delivery_files(wt: Path, base: str | None) -> list[str]:
    """交付口径：已提交（相对 base）+ 未提交改动的并集，去重保序。

    `changed_files()` 只看相对 HEAD 的未提交改动；agent 自己 commit 过后
    worktree 是干净的，它返回空，结果闸门会误判「零改动」failed（T-0286）。
    产结果与越界检查用本函数；stage 仍按未提交改动走，二者不混。
    base 取不到时 base_diff_files 返回空，自动退回旧口径。
    """
    out: list[str] = []
    seen: set[str] = set()
    for f in [*base_diff_files(wt, base), *changed_files(wt)]:
        if f and f not in seen:
            seen.add(f)
            out.append(f)
    return out


def upstream_landed_files(wt: Path, base: str | None) -> list[str]:
    """本地 `<base>` 与 `origin/<base>` 之间别人已经 land 的文件。

    只用来把「本卡越界」和「上游已 land」分开报，不参与放行判断：基线本身
    已经切到 origin/<base>，正常路径下两者不会混。离线时这个集合为空。
    """
    if not base:
        return []
    local, remote = base, f"origin/{base}"
    if not (rev_parse(wt, local) and rev_parse(wt, remote)):
        return []
    p = git(["-c", "core.quotePath=false", "diff", "--name-only",
             f"{local}...{remote}"], wt, check=False)
    return [l.strip() for l in p.stdout.splitlines() if l.strip()]


def split_scope(oop, landed) -> tuple[list[str], list[str]]:
    """把越界清单拆成（本卡真越界, 上游已 land 而基线没跟上）。"""
    landed_set = set(landed or [])
    real = [f for f in oop if f not in landed_set]
    upstream = [f for f in oop if f in landed_set]
    return real, upstream


def delivery_paths(declared, files) -> list[str]:
    """提交时要 stage 的路径：从改动里剔除 `.hive/` 运行时文件，除非卡面显式点名。

    `.hive/`（task.md、summary.md）是 worker 的运行目录，真正的归档在
    `results/<tid>.json`；旧实现用 `git add -A`，会把改写后的 `.hive/summary.md`
    一起带进 task 分支（T-0246）。
    """
    allow = {str(p).strip() for p in (declared or []) if str(p).strip()}
    return [f for f in files if not (f.startswith(".hive/") and f not in allow)]


def stage_paths(wt: Path, files, declared=()) -> None:
    """只 stage 这些路径（含删除、重命名）；不存在且未被跟踪的跳过。

    另外把**已跟踪但非交付**的 `.hive/` 运行时文件从索引移除（工作区文件保留），
    这样 task 分支树上不会带上一张卡的小结；卡面显式点名的除外（T-0246）。
    """
    want = [f for f in files
            if not f.startswith(".hive/")
            and ((wt / f).exists()
                 or git(["ls-files", "--", f], wt, check=False).stdout.strip())]
    if want:
        git(["add", "-A", "--", *want], wt)
    allow = {str(p).strip() for p in (declared or []) if str(p).strip()}
    tracked = git(["-c", "core.quotePath=false", "ls-files", "--", ".hive/"],
                  wt, check=False).stdout.splitlines()
    drop = [p for p in tracked if p.strip() and p.strip() not in allow]
    if drop:
        git(["rm", "--cached", "--ignore-unmatch", "--", *drop], wt)


def out_of_paths(declared, files) -> list[str]:
    """改动里不在任务卡声明的 paths 白名单内的文件。

    paths 为空表示不约束（返回空列表）；声明了就按「文件本身 or 它的子路径」判定。
    """
    allow = [str(p).strip().rstrip("/") for p in (declared or []) if str(p).strip()]
    if not allow:
        return []
    bad = []
    for f in files:
        if any(f == a or f.startswith(a + "/") for a in allow):
            continue
        bad.append(f)
    return bad


def strict_paths(cfg: dict) -> bool:
    """越界是否直接判失败。默认只警告，避免一上来就把正常流程卡死。"""
    v = (os.environ.get("HIVE_STRICT_PATHS") or "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    return bool(cfg.get("strict_paths"))


def _card_paths_at_creation(root, tid: str, project: str = DEFAULT_PROJECT):
    """卡面创建时的 paths（从协调仓里「新增该卡」的那次提交反推）。

    返回 None 表示查不到（新卡尚未提交 / 不是 git 仓 / 历史被改写），
    此时不做「路径被改过」的判断，避免把未知当成越界。
    """
    rel = card_relpath(tid, project)
    logp = git(["log", "--diff-filter=A", "--format=%H", "--", rel],
               root, check=False)
    if logp.returncode != 0:
        return None
    shas = [x for x in logp.stdout.split() if x.strip()]
    if not shas:
        return None
    sha = shas[-1]                     # git log 新→旧，最后一行才是首次新增
    show = git(["show", f"{sha}:{rel}"], root, check=False)
    if show.returncode != 0 or not show.stdout.strip():
        return None
    try:
        data, _body = parse_card_text(show.stdout, f"{sha}:{rel}")
    except HiveError:
        return None
    return [str(x) for x in (data.get("paths") or [])]


def paths_amendment_of(root, tid: str, card) -> dict | None:
    """卡面 paths 相对创建时的增删；没有变化/查不到返回 None（T-0797）。"""
    created = _card_paths_at_creation(root, tid, project_of(card))
    if created is None:
        return None
    current = [str(x) for x in ((card or {}).get("paths") or [])]
    created_set, current_set = set(created), set(current)
    added = [p for p in current if p not in created_set]
    removed = [p for p in created if p not in current_set]
    if not added and not removed:
        return None
    return {"added": added, "removed": removed}


def task_paths_from_commit(repo: Path, sha: str) -> list[str]:
    """从一次提交反推改动的文件列表（供 `task new --paths-from-commit`）。"""
    p = git(["-c", "core.quotePath=false", "show", "--name-only", "--format=",
             str(sha)], repo, check=False)
    if p.returncode != 0:
        raise HiveError(f"git show {sha} 失败: {p.stderr.strip()[:300]}")
    return [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]


def task_paths_from_diff(repo: Path) -> list[str]:
    """从当前工作区反推改动文件（含未跟踪），供 `task new --paths-from-diff`。"""
    files: list[str] = []
    p = git(["-c", "core.quotePath=false", "diff", "--name-only", "HEAD"],
            repo, check=False)
    if p.returncode != 0:
        raise HiveError(f"git diff 失败: {p.stderr.strip()[:300]}")
    files += [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
    u = git(["-c", "core.quotePath=false", "ls-files", "--others",
             "--exclude-standard"], repo, check=False)
    if u.returncode == 0:
        files += [ln.strip() for ln in u.stdout.splitlines() if ln.strip()]
    # 去重且保序
    seen, out = set(), []
    for f in files:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def _fmt_scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def write_card(path: Path, data: dict, body: str) -> None:
    lines = ["---"]

    def _emit(k: str, v) -> None:
        # 二级块（T-0817）：`debate:` 这类结构，只支持两层 —— 子键是标量或
        # 标量列表。卡面语法到此为止，再深就明确报错，不做「猜缩进」。
        if isinstance(v, dict):
            lines.append(f"{k}:")
            for k2, v2 in v.items():
                if isinstance(v2, list):
                    lines.append(f"  {k2}:")
                    lines.extend(f"    - {_fmt_scalar(x)}" for x in v2)
                else:
                    lines.append(f"  {k2}: {_fmt_scalar(v2)}")
            return
        if isinstance(v, list):
            if not v:
                lines.append(f"{k}:")
            else:
                lines.append(f"{k}:")
                lines.extend(f"  - {_fmt_scalar(x)}" for x in v)
        else:
            lines.append(f"{k}: {_fmt_scalar(v)}")

    for k in TASK_FIELDS:
        if k in data:
            _emit(k, data[k])

    # 保留卡面上的自定义字段（如 allow_empty_diff）。
    # 历史问题：这里只按 TASK_FIELDS 输出，retry / take 重写卡片时会把未登记字段吞掉 ——
    # T-0227 因此在「加了开关 → retry → 开关消失 → 又判零改动」之间反复了一轮。
    # 规则：只保留非 TASK_FIELDS 且不带下划线的键（下划线是内部字段，如 _body/_path）。
    for k, v in data.items():
        if k in TASK_FIELDS or k.startswith("_"):
            continue
        _emit(k, v)

    lines.append("---")
    path.write_text("\n".join(lines) + "\n" + body, encoding="utf-8")


# --------------------------------------------------------------------------- #
# git 底层：把「一个文件」提交成某个分支，不打断当前工作区
# --------------------------------------------------------------------------- #

def commit_file_to_ref(repo: Path, path: str, content: str, ref: str,
                       parent: str = "origin/main", message: str = "",
                       force: bool = False) -> str:
    """构造 commit(parent=origin/main, tree=main+<path>) 并 push 到 refs/heads/<ref>。

    push 非快进会被 git 服务端拒绝 —— 这正是 claim 的原子性来源（保持非快进）。
    force=True 时改走 --force-with-lease：用于 result，新结果必须能顶掉上一次，
    否则重跑一次就在 `res/<tid>` 上非快进失败，结果永远落不进去。
    返回 commit sha；失败抛 HiveError。
    """
    parent_sha = rev_parse(repo, parent)
    if not parent_sha:
        raise HiveError(f"{repo} 找不到 {parent}，先 git fetch")
    blob = git(["hash-object", "-w", "--stdin"], repo, input=content).stdout.strip()
    # 用独立 index：即使多个 worker 共用同一个 clone，也不会互相踩 index
    fd, idx = tempfile.mkstemp(prefix="hive-index-")
    os.close(fd)
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    try:
        run(["git", "read-tree", parent_sha], cwd=repo, env=env)
        run(["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"],
            cwd=repo, env=env)
        tree = run(["git", "write-tree"], cwd=repo, env=env).stdout.strip()
        commit = run(
            ["git", *IDENT, "commit-tree", tree, "-p", parent_sha,
             "-m", message or f"hive: {path}"],
            cwd=repo, env=env,
        ).stdout.strip()
        git_net(["push", *(["--force-with-lease"] if force else []),
                 "origin", f"{commit}:refs/heads/{ref}"], repo)
        return commit
    finally:
        try:
            os.unlink(idx)
        except OSError:
            pass


def read_ref_file(repo: Path, ref: str, path: str):
    p = git(["show", f"{ref}:{path}"], repo, check=False)
    if p.returncode != 0:
        return None
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return p.stdout


def read_ref_files_batch(repo: Path, specs: list[str]) -> dict[str, str | None]:
    """一次 ``git cat-file --batch`` 读回多个 ``<ref>:<path>`` 的内容。

    逐卡 ``git show`` 的扇出在 Windows 上是纯进程开销：248 张卡 × 3 类 ref
    （claim/res/status）× ~0.3s ≈ 200s+，`status --json` 被拖到分钟级、看板
    刷新循环被 120s 超时腰斩（2026-11-16 实测；git fetch 本身只要 1s）。
    一个子进程替代 N 个。

    返回 {spec: 内容文本}，缺失的 ref 值为 None；解析不出预期条数时返回
    空 dict，调用方回退逐个 read_ref_file，绝不比原来更差。

    实现注：必须拿**字节**输出——cat-file 的 size 是字节数，而含中文的
    JSON 字节数≠字符数。run() 的代理层统一把 stdout 解码成文本，这里走
    它的直通分支（显式 stdout=PIPE 即透传真 subprocess）；cat-file 不会
    fork 长寿网络后代，T-0285 的 EOF 挂死风险不适用于这条命令。
    """
    if not specs:
        return {}
    stdin = ("\n".join(specs) + "\n").encode("utf-8")
    try:
        with _GIT_LOCK:
            p = subprocess.run(["git", "cat-file", "--batch"], cwd=str(repo),
                               input=stdin, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, check=False,
                               timeout=120, **no_window_kwargs())
    except Exception:  # noqa: BLE001  批量读只是加速器，失败不致命
        return {}
    if p.returncode != 0:
        return {}
    data = p.stdout or b""
    out: dict[str, str | None] = {}
    pos = 0
    for spec in specs:
        nl = data.find(b"\n", pos)
        if nl < 0:
            return {}                      # 输出不完整：整体放弃
        header = data[pos:nl].decode("utf-8", "replace").strip()
        pos = nl + 1
        if not header or header.endswith(" missing"):
            out[spec] = None                # ref 不存在：缓存住「缺失」
            continue
        parts = header.split(" ", 2)
        if len(parts) != 3 or not parts[2].isdigit():
            return {}                      # 头部不认识：整体放弃
        size = int(parts[2])
        if pos + size > len(data):
            return {}
        out[spec] = data[pos:pos + size].decode("utf-8", "replace")
        pos += size + 1                     # 内容后还带一个换行
    if len(out) != len(specs):
        return {}
    return out


PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

# 任务卡状态机。加新状态时务必同步改这几个集合，别让「在飞」的判断散落在各处字符串比较里。
STATES = ("ready", "assigned", "running", "needs_review",
          "conflict", "blocked", "done", "shelved")
IN_FLIGHT_STATES = ("assigned", "running")   # 占了并发额度、worker 会去接的
# dispatch / worker / MCP 一律跳过的状态。前三态是「需要人或另一个 agent 介入」，
# shelved 是「情况已知、暂时封存」：doctor 只报前三态，搁置卡不算挂账、不进告警。
HANDOFF_STATES = ("needs_review", "conflict", "blocked", "shelved")
# blocked 与 conflict 分开：conflict 是「必须尽快解」，doctor 按 error 报；blocked 是等资源
ERROR_STATES = ("conflict",)
SHELVED_STATE = "shelved"                    # 单一真源，别在各处写裸字符串

# 交付态（T-0435）：submit 产出的结果落在 `res/<tid>` 上，**卡面 state 不跟着改**
# （`cmd_submit` 只推 res 分支，done 归 land/close）。于是「已 Submit」和「从没
# 交过」在卡面上长得一模一样，读卡面的人只能靠再跑一次 `hive result` 才能分辨。
# 这里把「履历上确实交过货」派生成一个展示态，专门给读卡面的那几个入口用：
#   * `Hive.delivery_state()` —— 读卡面 + 结果推导（卡面不动，只读）
#   * `hive task list` / `hive status` 共用同一个推导，两条命令的 state 列
#     不许再打架（2026-11-21 主控连合 T-0429/0430/0431 时被「已交货却一直显示
#     assigned」骗了三次；MCP 的卡列表仍是卡面口径，另开卡跟进）。
# **它不进 STATES**：谁都不能把一个展示态写进卡面，终态永远只有 done/closed。
DELIVERED_STATE = "submitted"
# 终态：结果怎么变都不许把它们翻回去（只认卡面）。
_TERMINAL_STATES = ("done", "closed")
# 推导时排除的卡面态：搁置/挂起是人做过的决定，有结果也不该被一个展示态盖掉。
_DELIVERY_KEEP_STATES = (SHELVED_STATE, "blocked", "conflict", "needs_review") + \
    _TERMINAL_STATES
# 各类 ref 分支上 JSON 的目录：res/<tid> → results/<tid>.json 等。
# 加新 ref 类型时只改这一处，`prime_ref_cache` 与 `cmd_status` 都从这里取。
_REF_FILE_DIRS = {"claim": "claims", "res": "results", "status": "status"}
# 归档结果（close 后落在 main 的 results/<tid>.json）也当一类 ref 读，
# 但它的 ref 名不是 `origin/<kind>/<tid>` 而是 `origin/main`（T-0735）。
ARCHIVED_RESULT_REF = "origin/main"


def status_prime_specs(cards: dict, kinds: tuple[str, ...] = ("claim", "status")
                       ) -> "list[str]":
    """``status`` 预热用的一批 ``<ref>:<path>``，**按卡所属项目命名空间**算（T-0735）。

    这里过去在 ``cmd_status`` 里手写成 ``origin/claim/<tid>`` —— 漏了项目段，
    而 ``claim_info()`` / ``status_info()`` 读的是
    ``origin/{branch_ref(kind, tid, project)}``。于是非 default 项目的每一张卡
    100% 缓存 miss，逐卡退回一个 ``git show``（Windows 上 ~0.5s/次）。
    2026-12-09 实测：586 卡里 45 张 hiveteam 卡贡献 45 次回退、约 23s，
    占逐卡阶段的一半。

    纯函数，方便单测；``res`` 走 ``prime_ref_cache``（它本来就带 project）。
    """
    specs = []
    for tid, card in cards.items():
        project = project_of(card)
        for kind in kinds:
            rel = _REF_FILE_DIRS.get(kind)
            if rel:
                specs.append(
                    f"origin/{branch_ref(kind, tid, project)}:{rel}/{tid}.json")
    return specs


def archived_result_spec(tid: str) -> str:
    """归档结果在 main 上的读取 spec（供批量预热与逐卡回退共用同一个 key）。"""
    return f"{ARCHIVED_RESULT_REF}:results/{tid}.json"


def existing_ref_tids(repo: Path, kind: str) -> set[str] | None:
    """``refs/remotes/origin/<kind>/*`` 里实际存在的卡号集合（T-0739）。

    590 张卡时仓库里只有 72 个 ``origin/res/*``，而 `prime_ref_cache` 过去对
    每张卡都盲拼 ``origin/res/<tid>:results/<tid>.json``：590 个不存在的 ref
    全被 ``cat-file --batch`` 逐个解析（本机 600 个缺失 ref 实测 2.18s，含内容
    读取 6.99s）。一次 ``for-each-ref`` 拿到存续集合，缺失的直接记 ``None``，
    不再进批量。

    返回 ``None`` 表示列表拿不到（非 git 仓 / 命令失败），调用方必须退回
    「全量盲拼」的老行为 —— 数据宁可多读，不能少读。
    """
    prefix = f"refs/remotes/origin/{kind}/"
    p = git(["for-each-ref", "--format=%(refname)", prefix],
            repo, check=False)
    if p.returncode != 0:
        return None
    tids: set[str] = set()
    for line in (p.stdout or "").splitlines():
        ref = line.strip()
        if not ref.startswith(prefix):
            continue
        tid = ref[len(prefix):].strip("/").rsplit("/", 1)[-1]
        if tid:
            tids.add(tid)
    return tids


def _pct(values, p: int) -> float:
    if not values:
        return 0.0
    k = max(0, min(len(values) - 1, int(round((p / 100.0) * (len(values) - 1)))))
    return float(values[k])


def _fmt_dur(seconds: float) -> str:
    if not seconds:
        return "-"
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"


# --------------------------------------------------------------------------- #
# 协调仓库
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# status 快照缓存（T-0706）
#
# 557 张卡时 `hive status --json` 实测 57~66s（关掉 autosync 也要 57s）：慢在
# 逐卡的 cat-file/解析与 land_probe，不在 fetch。看板/脚本每次都要等近一分钟，
# 多机并发时还重复扫同一份协调仓。
#
# 这里给一条**显式**快路径：`status --json --fast` 秒级返回上次快照并标注
# ``age_s``；快照过期就在后台起一个子进程刷新，绝不拿旧数据冒充新数据
# （``cache.stale=True`` 明说）。默认 `status` 语义一个字都不改。
# --------------------------------------------------------------------------- #

STATUS_CACHE_FILE = "status-cache.json"
STATUS_CACHE_TTL_ENV = "HIVE_STATUS_CACHE_TTL"
STATUS_CACHE_TTL_S = 60.0


def status_cache_path(hive_dir) -> Path:
    return Path(hive_dir) / ".hive" / STATUS_CACHE_FILE


def status_cache_ttl() -> float:
    raw = (os.environ.get(STATUS_CACHE_TTL_ENV) or "").strip()
    if not raw:
        return STATUS_CACHE_TTL_S
    try:
        value = float(raw)
    except ValueError:
        return STATUS_CACHE_TTL_S
    return value if value > 0 else STATUS_CACHE_TTL_S


def read_status_cache(hive_dir) -> tuple[dict | None, dict]:
    """读上次快照；返回 ``(payload, meta)``，没有/损坏时 payload 为 None。"""
    path = status_cache_path(hive_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, {"path": str(path), "exists": path.exists()}
    if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
        return None, {"path": str(path), "exists": True}
    built = raw.get("built_epoch")
    try:
        age = max(0.0, time.time() - float(built))
    except (TypeError, ValueError):
        age = 0.0
    return raw, {
        "path": str(path), "exists": True, "built_at": raw.get("built_at") or "",
        "age_s": round(age, 1), "ttl_s": status_cache_ttl(),
        "stale": age > status_cache_ttl(),
        "count": len(raw["tasks"]),
    }


def write_status_cache(hive_dir, payload: dict, extra: dict | None = None) -> Path:
    """原子写快照（tmp + replace），返回文件路径。"""
    path = status_cache_path(hive_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dict(payload or {})
    body["built_epoch"] = time.time()
    body["built_at"] = iso()
    body["hive_version"] = VERSION if "VERSION" in globals() else ""
    if extra:
        body.update(extra)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def spawn_status_refresh(hive_dir) -> bool:
    """后台起一个 `status --json --refresh-cache` 刷新快照。

    `HIVE_STATUS_NO_REFRESH=1` 时不起（测试/离线场景）；进程完全脱离，
    输出丢弃 —— 刷新失败最多让快照继续旧，不影响这条命令的返回。
    """
    if (os.environ.get("HIVE_STATUS_NO_REFRESH") or "").strip().lower() in (
            "1", "true", "yes", "on"):
        return False
    cmd = [sys.executable, str(Path(__file__).resolve()), "--dir",
           str(hive_dir), "status", "--json", "--refresh-cache"]
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
              "stderr": subprocess.DEVNULL, "close_fds": True,
              "cwd": str(hive_dir)}
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                                  | getattr(subprocess,
                                            "CREATE_NEW_PROCESS_GROUP", 0x200))
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except OSError as exc:     # 起不来就明说，别假装刷新了
        log(f"status 快照后台刷新起不来：{exc}")
        return False


class Hive:
    def __init__(self, directory: str | os.PathLike):
        self.dir = Path(directory).expanduser().resolve()
        if not (self.dir / ".git").exists():
            raise HiveError(f"{self.dir} 不是 git 仓库（先 hive init）")
        # T-0604：Worker 会把自己的 projects 注入这里，之后本实例所有 fetch
        # （sync_main / claim 退避 / submit）自动走稀疏 refspec。未注入时保持
        # 全量 —— 总控、看板、doctor、单测的老行为一点不改。
        self._fetch_projects: list[str] | None = None
        self._fetch_agent = ""

    def set_fetch_scope(self, projects=None, agent: str = "") -> None:
        """把当前 agent 的项目集合绑到这个 Hive 实例的 fetch 上。"""
        self._fetch_projects = (None if projects is None
                                else normalize_projects(projects))
        self._fetch_agent = agent or self._fetch_agent

    # -- 基本读写 ---------------------------------------------------------- #
    def _project_index(self) -> dict[str, str]:
        """tid → project 的懒缓存（只读文件树，不读卡内容；新建/移动后失效）。"""
        idx = getattr(self, "_project_idx", None)
        if idx is None:
            idx = {}
            for p in iter_card_files(self.dir):
                idx[p.stem] = project_of_dir(p, self.dir)
            self._project_idx = idx
        return idx

    def _invalidate_project_index(self) -> None:
        self._project_idx = None

    def _project_for(self, tid: str, card=None) -> str:
        if card is not None:
            return project_of(card)
        return self._project_index().get(str(tid), DEFAULT_PROJECT)

    def fetch(self, projects=None, all_projects: bool = False) -> None:
        """同步远端引用；Worker 绑了 projects 时只拉自己组的命名空间。

        降级：稀疏 refspec 被旧 git / 服务端拒绝时，打印告警并**立刻回退一次
        全量**（不是静默空仓，也不是无限重试）。回退成功仍满足「能干活」，
        但那一次确实全量传了 —— 日志里说清楚，免得排障时误以为隔离生效。
        """
        specs = fetch_refspecs(
            self._fetch_projects if projects is None else projects,
            all_projects=all_projects)
        sparse = specs != ["+refs/heads/*:refs/remotes/origin/*"]
        try:
            git_net(["fetch", "--prune", "origin", *specs], self.dir)
        except HiveError as exc:
            if not sparse:
                raise
            log(f"⚠ 组内稀疏 fetch 失败（{exc}）；回退一次全量 fetch "
                "+refs/heads/*:refs/remotes/origin/*")
            git_net(["fetch", "--prune", "origin",
                     "+refs/heads/*:refs/remotes/origin/*"], self.dir)
            return
        if not sparse:
            return
        # git 的 refspec 通配符会跨 '/'（`claim/*` 也能匹配 claim/<p>/T-x），
        # 所以拉完之后按项目清理远端跟踪引用，确保「本地看不见别组」不只是
        # 业务层过滤。只删 refs/remotes/origin/*，绝不动本地分支与工作区。
        self._prune_out_of_scope_refs(
            normalize_projects(self._fetch_projects if projects is None else projects))
        stamp = _scope_stamp_path(self.dir, self._fetch_agent)
        try:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(json.dumps({
                "agent": self._fetch_agent,
                "projects": normalize_projects(
                    self._fetch_projects if projects is None else projects),
                "at": iso(),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:  # 时间戳只是展示用，不能因为写不进去就挡住同步
            log(f"组内 fetch 时间戳写入失败（忽略）: {e}")

    def _prune_out_of_scope_refs(self, projects: list[str]) -> None:
        """删掉不属于加入项目的远端跟踪 claim/res/status 引用。"""
        try:
            p = git(["for-each-ref", "--format=%(refname)",
                     "refs/remotes/origin/claim", "refs/remotes/origin/res",
                     "refs/remotes/origin/status"], self.dir, check=False)
        except HiveError as e:  # 清不掉最多是多了几条引用，不影响正确性
            log(f"组外引用清理失败（忽略）: {e}")
            return
        for ref in (p.stdout or "").split():
            # refs/remotes/origin/claim/T-0001      → tail = ['T-0001']（default 平坦）
            # refs/remotes/origin/claim/<p>/T-0002  → tail = ['<p>', 'T-0002']
            tail = ref.split("/")[4:]
            if not tail:
                continue
            ns = tail[0]
            flat = len(tail) == 1
            keep = ((flat and DEFAULT_PROJECT in projects)
                    or (not flat and ns in projects))
            if keep:
                continue
            git(["update-ref", "-d", ref], self.dir, check=False)

    def warn_empty_project_fetch(self, projects=None) -> "list[str]":
        """首次切组内却一条 claim/<p>/ 都没有、但 main 上有该项目卡 ⇒ 告警。

        「0 任务」和「fetch 过滤配错/该组还没派活」在界面上是同一个样子，
        所以必须在这里显式区分；只提示一次，避免每 30s 刷屏。
        """
        scopes = normalize_projects(
            self._fetch_projects if projects is None else projects)
        warned = getattr(self, "_warned_empty_projects", None)
        if warned is None:
            warned = set()
            self._warned_empty_projects = warned
        out: list[str] = []
        for project in scopes:
            if project == DEFAULT_PROJECT or project in warned:
                continue
            refs = git(["for-each-ref", "--format=%(refname)",
                        f"refs/remotes/origin/claim/{project}/"],
                       self.dir, check=False)
            if (refs.stdout or "").strip():
                continue
            tree = git(["ls-tree", "-r", "--name-only", "origin/main",
                        f"tasks/{project}/"], self.dir, check=False)
            cards = [line for line in (tree.stdout or "").split()
                     if re.fullmatch(rf"tasks/{re.escape(project)}/T-\d+\.md", line)]
            if not cards:
                continue
            warned.add(project)
            msg = (f"项目 {project} 在 main 上有 {len(cards)} 张卡，但 "
                   f"origin/claim/{project}/ 一条都没有：可能尚未有该组任务或 "
                   "fetch 过滤配置有误（不按 0 任务处理）")
            log(f"⚠ {msg}")
            out.append(msg)
        return out

    def sync_main(self) -> None:
        """把协调仓库的本地 main 对齐到 origin/main，写操作前调用。

        只 fetch 不 reset 是不够的：卡片和结果是**工作区文件**，不 reset 读到的还是旧卡。
        更麻烦的是自举场景 —— 协调仓库和代码仓是同一个，`land` 刚把 main 推走，
        紧接着 `close` 还在旧的本地 main 上提交，`git push origin main` 必然非快进被拒。

        安全边界：本地领先（有 origin 没有的提交）就不动，让 push 正常把它们带上去；
        落后或分叉才 reset —— 且工作区必须是干净的，否则宁可报错也不丢人的改动。

        T-0702：**hive 自己写的簿记不算"人的改动"**。`retry` 会把卡面 state 改成
        assigned、retries+1、加 fence，这些改动一旦没提交就摊在工作区里；等那张卡
        在别处完成并 land 之后，本地这份过期簿记会让整台机器锁死（T-0678 领取现场：
        唯一脏文件就是 T-0674.md 的三个簿记字段）。所以这里先分类：全是簿记 → 按
        origin 覆盖并说明丢了哪张卡的哪些字段；沾到语义字段（title/paths/verify/正文
        等）→ 仍然拒绝，交给人。
        """
        self.fetch()
        head = rev_parse(self.dir, "HEAD")
        remote = rev_parse(self.dir, "origin/main")
        if not remote or not head or head == remote:
            return
        ahead = git(["merge-base", "--is-ancestor", "origin/main", "HEAD"],
                    self.dir, check=False).returncode == 0
        if ahead:
            return
        # 只看**已跟踪**文件的改动：reset --hard 会丢的就是这些。
        # 未跟踪的文件（草稿、编辑器 lock 文件）reset 不会动，不该拦着同步 ——
        # 否则总控只要有个零散文件，land → close 就会在这里卡死。
        dirty = git(["status", "--porcelain", "--untracked-files=no"],
                    self.dir, check=False).stdout.strip()
        if dirty:
            discard, touched = classify_bookkeeping_dirty(self.dir, dirty)
            if discard:
                detail = "；".join(f"{p} → {', '.join(sorted(f)) or '（无字段）'}"
                                  for p, f in sorted(touched.items()))
                log(f"协调仓落后 origin/main，本地只有簿记改动，按 origin 覆盖：{detail}")
                git(["reset", "--hard", "-q", "origin/main"], self.dir)
                return
            raise HiveError(
                "协调仓库落后于 origin/main，且有已跟踪文件被改动，不敢自动 reset。"
                "先处理掉这些改动（或手动 git pull）再跑：" + dirty.replace("\n", " ")[:200])
        git(["reset", "--hard", "-q", "origin/main"], self.dir)

    def _sync_for_commit(self) -> None:
        """只提交指定路径前，把协调仓对齐到 origin/main（close / land 收尾用）。

        和 sync_main 的分工：sync_main 服务「要读最新卡 / 要跑任务」的场景，落后且脏时
        宁可报错也不 reset（T-0129 立下的防数据丢失底线，不动它）；而 close 这类操作
        **只提交 tasks/<tid>.md + results/<tid>.json 两个指定路径**，本来就不该被
        工作区里无关的未提交改动拦住——多 agent 共用一台机器、主仓有人写到一半，那是
        日常（T-0133/T-0135 两晚被这块石头绊倒：合入推成功了，关卡却被拦下）。

        做法：落后就试 `merge --ff-only`。git 保证 ff 只更新 HEAD→origin/main 之间
        真正变化的文件——未提交改动只要不在其中就原样保留；万一真在其中，git 自己
        就会拒绝（"would be overwritten by merge"），不会丢任何东西。分叉等拿不到的
        情形才报错，并把脏文件列出来让人处理。
        """
        self.fetch()
        head = rev_parse(self.dir, "HEAD")
        remote = rev_parse(self.dir, "origin/main")
        if not remote or not head or head == remote:
            return
        if git(["merge", "--ff-only", "origin/main"], self.dir,
               check=False).returncode == 0:
            return
        dirty = git(["status", "--porcelain", "--untracked-files=no"],
                    self.dir, check=False).stdout.strip()
        raise HiveError(
            "协调仓库落后于 origin/main 且无法快进合并（未提交改动与传入改动重叠，"
            "或本地已分叉）。先处理掉这些改动再跑：" + dirty.replace("\n", " ")[:200])

    def _add(self, paths: list[str]) -> None:
        """只 stage 这些路径（已删除但仍被跟踪的也算，好把删除记进去）。

        路径不存在且没被跟踪时跳过 —— `git add -- 不存在的路径` 会直接 fatal。
        """
        want = []
        for p in paths:
            if (self.dir / p).exists():
                want.append(p)
            elif git(["ls-files", "--", p], self.dir, check=False).stdout.strip():
                want.append(p)
        if want:
            git(["add", "-A", "--", *want], self.dir)

    def commit_and_push(self, message: str, paths: list[str] | None = None) -> bool:
        """提交并推 main。给了 paths 就只提交这些文件。

        为什么必须收口：协调仓库的 main 是审计记录（卡片、结果、租约都在上面）。
        以前无条件 `git add -A`，总控工作区里任何未提交的改动都会被卷进这一次提交 ——
        提交信息说「加一张卡」，内容却是一个完整功能，事后没法靠 git log 回溯。
        已经发生过两次（MCP 那 705 行、sync_main 那个修复）。

        没给 paths 时保留老的全量行为（向后兼容），但会打一条告警。
        """
        if paths is not None:
            self._add(paths)
        else:
            log("commit_and_push 未指定 paths：将提交工作区全部改动"
                "（总控自己的手头活也会被卷进去）")
            git(["add", "-A"], self.dir)
        if git(["diff", "--cached", "--quiet"], self.dir, check=False).returncode == 0:
            return False
        git([*IDENT, "commit", "-m", message], self.dir)
        git_net(["push", "origin", "main"], self.dir)
        return True

    def _card_paths(self, tid: str, owner: str | None = None,
                    project: str = DEFAULT_PROJECT) -> list[str]:
        """一张卡在协调仓库里涉及的文件：任务卡 + 收件箱信号（+ 归档结果）。"""
        out = [card_relpath(tid, project)]
        if owner:
            out.append(f"inbox/{owner}/{tid}.md")
        out.append(f"results/{tid}.json")
        return out

    def _card_commit_paths(self, tid: str, owner: str | None = None) -> list[str]:
        """``_card_paths`` 的项目感知版：按卡**实际所在项目**算卡面路径（T-0733）。

        非 default 项目的卡面在 ``tasks/<project>/<tid>.md``，而 ``_card_paths``
        默认按 ``tasks/<tid>.md`` 算。后者不存在、又没被跟踪，``_add`` 会按
        「不存在且未跟踪就跳过」静默丢掉 —— assign/take/retry 之类只写一张卡的
        入口就只提交了 inbox 便条，卡面改动留在工作区（T-0722/T-0723 现场，
        store 后端下更隐蔽：store 已 assigned、Git 卡面还是 ready）。

        刻意按**磁盘上卡文件的位置**解析（``iter_card_paths``，几次 stat），
        不用 ``_project_for`` 的懒缓存：MCP server 是长驻进程，缓存可能停留在
        「这张卡还没 fetch 下来」时的状态，正好会把路径算回 default。

        default 项目下与 ``_card_paths(tid, owner)`` 逐字节相同，零迁移。
        """
        found = iter_card_paths(self.dir, tid)
        project = project_of_dir(found[0], self.dir) if found else DEFAULT_PROJECT
        return self._card_paths(tid, owner, project=project)

    def _overlay_store_state(self, data: dict) -> dict:
        """store 模式下用运行时 state/owner/retries 覆盖 Git 卡面。

        规则见模块级 `overlay_store_state`：**只有 store 里存在有效租约时才覆盖**。
        """
        if claim_backend() != "store":
            return data
        # 搁置是人的决定，优先级最高：万一 store 里还留着一份旧租约（集群暂时
        # 不可达导致 store_release 没成功），也不该把卡面覆盖回 running。
        if data.get("state") == SHELVED_STATE:
            return data
        return overlay_store_state(data, local_store())

    def cards(self, prime_kinds: tuple[str, ...] = ("res",)) -> dict[str, dict]:
        out = {}
        for p in iter_card_files(self.dir):
            data, body = parse_card(p)
            data["_body"], data["_path"] = body, p
            # 卡面没写 project 时按目录补一份（默认组不落盘，只在内存里
            # 给下游分支拼接用；默认组仍是零迁移）。
            data.setdefault("project", project_of_dir(p, self.dir))
            out[data["id"]] = self._overlay_store_state(data)
        try:
            self.prime_ref_cache(out, kinds=prime_kinds)
        except Exception as e:  # noqa: BLE001  批量读只是加速器，失败退回逐个读
            log(f"批量预读 res 结果失败（退回逐个读）: {e}")
            self._ref_cache = {}
        return out

    def prime_ref_cache(self, cards: dict, kinds: tuple[str, ...] = ("res",)) -> bool:
        """一次 ``git cat-file --batch`` 把多张卡的 ref 文件读进 ``_ref_cache``。

        ``cmd_status`` 早就在自己的循环里做这件事（T-0219 的性能修复），但
        ``cards()`` 的其它调用方 —— 尤其 ``task list`` / ``_status_summary``——
        过去只读卡面，看不到「已经 submit 但还没 close」的结果（T-0435）。
        现在统一走这里：一次批量读，结果对全部调用方可见。

        返回是否真的预热成功；失败时 ``_ref_cache`` 是空 dict，``_read_ref_cached``
        会照旧逐个 ``read_ref_file``，行为不比以前差。

        T-0735：``res`` 那轮顺带把**归档结果**（``origin/main:results/<tid>.json``，
        只对卡面终态、且工作区没有 ``results/<tid>.json`` 的卡）也塞进同一次批量。
        ``result_info()`` 的第三层以前每张这类卡单起一个 ``git show``
        （2026-12-09 实测 586 卡里 23 张，约 12s）。批量失败时第三层照旧回退。

        T-0739：``res`` spec 不再对每张卡盲拼 —— 先用 1 次 ``for-each-ref``
        取存续的 ``origin/res/*`` 集合，缺失的卡直接写缓存 ``None``（读的时候
        零子进程），只有真正存在的 ref 才进 ``cat-file --batch``。
        590 卡时约 590 个 res spec 只有 72 个存在（卡面在慢启动环境下实测
        这一项 6.99s），现在是一次列表 + 72 条批量。
        """
        specs: list[str] = []
        known_missing: list[str] = []
        existing_res = existing_ref_tids(self.dir, "res") if "res" in kinds else None
        for tid, card in cards.items():
            project = project_of(card)
            for kind in kinds:
                rel = _REF_FILE_DIRS.get(kind)
                if not rel:
                    continue
                spec = f"origin/{branch_ref(kind, tid, project)}:{rel}/{tid}.json"
                if kind == "res" and existing_res is not None and tid not in existing_res:
                    # 存续集合里没有：直接记 None，别让 cat-file 去解析不存在的 ref。
                    known_missing.append(spec)
                    continue
                specs.append(spec)
            if "res" in kinds and not (self.dir / "results" / f"{tid}.json").exists():
                if str(card.get("state") or "").strip().lower() in _TERMINAL_STATES:
                    specs.append(archived_result_spec(tid))
        if specs:
            batch = read_ref_files_batch(self.dir, specs)
            if not batch:
                # 批量失败：整体放弃，逐卡回退（与改造前一致）。
                self._ref_cache = {}
                return False
            cache = dict(batch)
        else:
            cache = {}
        for spec in known_missing:
            cache.setdefault(spec, None)
        self._ref_cache = cache
        return bool(cache)

    def card(self, tid: str) -> dict:
        p = self.dir / card_relpath(tid, self._project_for(tid))
        if not p.exists():
            # T-0219：冷卡在 tasks/archive/YYYY-MM/ 下。详情按 id 现取时两处都看，
            # 否则归档过的卡 reopen/close 会直接报「没有任务」，看起来像丢卡。
            cold = self.archived_cards().get(str(tid))
            if cold is None:
                raise HiveError(f"没有任务 {tid}")
            return self._overlay_store_state(cold)
        data, body = parse_card(p)
        data["_body"], data["_path"] = body, p
        return self._overlay_store_state(data)

    def archived_cards(self) -> dict[str, dict]:
        """冷目录里的卡（`archived: true`）。归档模块未部署时返回空字典。"""
        try:
            import hive_archive
        except ImportError:  # pragma: no cover - 残缺部署
            return {}
        return hive_archive.archived_cards(self.dir)

    def save_card(self, data: dict, body: str | None = None) -> None:
        p = data["_path"]
        write_card(p, data, data["_body"] if body is None else body)

    def agent(self, name: str) -> dict:
        p = self.dir / "agents" / f"{name}.json"
        if not p.exists():
            raise HiveError(f"没有登记 agent {name}")
        return json.loads(p.read_text(encoding="utf-8"))

    def _read_ref_cached(self, ref: str, path: str):
        """带批量的 ref 读：命中 ``_ref_cache`` 直接用，未预热回退逐个读。

        cmd_status 会先用 read_ref_files_batch 把全部卡的 claim/res/status
        一次性读回；其他调用方（submit/close 等单卡路径）没预热，行为与
        read_ref_file 完全一致。
        """
        spec = f"{ref}:{path}"
        cache = getattr(self, "_ref_cache", None)
        if cache is None or spec not in cache:
            return read_ref_file(self.dir, ref, path)
        raw = cache[spec]
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    def claim_info(self, tid: str):
        if claim_backend() == "store":
            store = local_store()
            if store is not None:
                claim = store.claim_info(tid)
                if not claim:
                    return None
                out = dict(claim)
                out["agent"] = out.get("owner") or ""
                out["lease_until"] = lease_until_iso(out.get("lease_until"))
                return out
        project = self._project_for(tid)
        return self._read_ref_cached(f"origin/{branch_ref('claim', tid, project)}",
                                     f"claims/{tid}.json")

    def status_info(self, tid: str):
        """agent 主动推送的任务进度（status/<tid> 分支）；没推过则 None。"""
        project = self._project_for(tid)
        return self._read_ref_cached(f"origin/{branch_ref('status', tid, project)}",
                                     f"status/{tid}.json")

    def result_info(self, tid: str):
        # 先看进行中的 res 分支，再看 close 后归档到 main 的 results/
        project = self._project_for(tid)
        data = self._read_ref_cached(f"origin/{branch_ref('res', tid, project)}",
                                     f"results/{tid}.json")
        if data is not None:
            return data
        local = self.dir / "results" / f"{tid}.json"
        if local.exists():
            try:
                return json.loads(local.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None
        # main 上的归档是「审计记录」，不是「本次结果」。reopen 会删掉工作区
        # 里的 results/<tid>.json，但 git 历史里那份还在；若对 ready/running 卡
        # 也回退，cmd_submit 的「已经有结果」闸门会把重跑永远挡住。
        # 所以第三层只对已关闭的卡生效。
        p = self.dir / card_relpath(tid, self._project_for(tid))
        state = ""
        if p.exists():
            try:
                card_data, _ = parse_card(p)
                state = str(card_data.get("state") or "").strip().lower()
            except (HiveError, OSError):
                state = ""
        else:
            # 归档卡在 tasks/archive/ 下，走 card() 的冷卡查找
            try:
                state = str(self.card(tid).get("state") or "").strip().lower()
            except HiveError:
                state = ""
        if state in ("done", "closed"):
            # T-0735：先查批量缓存，miss 才单起一个 git show。
            return self._read_ref_cached(ARCHIVED_RESULT_REF, f"results/{tid}.json")
        return None

    def result_state(self, tid: str, res=None):
        """这张卡现在该显示的 state：卡面 + 「交没交货」推导（T-0435）。

        背景：submit 只推 `res/<tid>`、不改卡面，于是「已提交待合入」和「从没交过」
        在卡面上是同一种模样。2026-11-21 主控连合 T-0429/0430/0431 时三次误判成
        「agent 没提交」，每次都去手工复核 + 代关，把自动 land 那条链废掉了。

        规则（先命中先返回）：
          * 卡面已是终态 done/closed   → 原样（结果怎么变都不翻回去）
          * 卡面是搁置/挂起/冲突/待审   → 原样（人做过的决定不该被展示态盖掉）
          * 有结果且状态 failed         → failed（没有对应卡面态，只能是展示态；
                                          看板/医嘱要能一眼看见它，不能显示 assigned）
          * 有结果且 done / 租约过期被 fence 掉 → submitted（已交付，等 land/close）
          * 其它                        → 卡面 state 原样

        为什么 fence 掉的结果也算「交过货」：worker 的租约被回收后才把结果推上来，
        内容不能合入（landable 会拒），但它确实交过 —— 不显示就更像「没交货」。
        """
        if res is None:
            res = self.result_info(tid)
        res = res if isinstance(res, dict) else {}
        card_state = str(self.card(tid).get("state") or "").strip().lower()
        return self.delivery_state(card_state, res)

    @staticmethod
    def delivery_state(card_state: str, res: dict | None) -> str:
        """``result_state`` 的纯函数内核（卡面态 + 结果 → 该显示的态）。"""
        state = str(card_state or "").strip().lower()
        if state in _DELIVERY_KEEP_STATES:
            return state
        res = res if isinstance(res, dict) else {}
        status = str(res.get("status") or "").strip().lower()
        if status == "failed":
            return "failed"
        if status == "done":
            return DELIVERED_STATE
        return state

    def display_state(self, card: dict, claim: dict | None = None,
                      res: dict | None = None) -> str:
        """`status` / `task list` **唯一**的显示态推导（T-0435）。

        两条规则叠加，顺序固定：
          1. 交付态：卡面 + 结果 → ready/assigned + 结果 done ⇒ submitted
             （见 `delivery_state`，卡面永远不改）
          2. 租约态：租约还在、还没有结果 —— 一律按 running 显示，因为
             worker 的取活路径看的是 claim 而不是卡面（store 后端 assign
             根本不写卡面 owner/state）。
        以前 `status` 自己写了一版、`task list` 只读卡面，两条命令对同一张卡
        给出不同答案；现在都从这里出。
        """
        state = self.delivery_state(card.get("state"), res)
        if claim and not res and state not in _DELIVERY_KEEP_STATES:
            # 搁置时已经把 claim 删了，但旧快照/多机同步窗口里可能还残留一份，
            # 绝不能让它把 shelved 推导回 running（那样卡又回到「进行中」了）。
            state = "running"  # 看板推导，不写回任务卡
        return state

    def task_row(self, tid: str, card: dict, res: dict | None = None,
                 claim: dict | None = None,
                 agent: dict | None = None) -> dict:
        """`hive task list` 的一行：卡面 + 交付态（T-0435）。

        ``card`` 必须是 ``cards()`` 里那一份（store overlay 已叠好）；``res`` /
        ``claim`` 给了就用（调用方已批量读过），没给就自己读一次。

        ``agent`` 给了就一并算出这张卡对**该 agent** 的机器可领性
        （T-0601 的 `machine_ok` / `machine_reasons`）。不给时两个字段分别是
        `None` / `[]` —— 老调用方与老输出一个字节都不变。

        结果里记着交货人时回填 owner：store 后端下 assign 只落 store，卡面
        owner 可能是空的，不补就看不出「谁交的」。
        """
        if res is None:
            res = self.result_info(tid)
        res = res if isinstance(res, dict) else {}
        claim = claim or {}
        # 显示态与 `hive status` 同一个内核：别的命令不许再自算一套（T-0435）
        state = self.display_state(card, claim, res)
        owner = card.get("owner") or claim.get("agent") or ""
        if state in (DELIVERED_STATE, "failed") and not owner:
            owner = str(res.get("agent") or "")
        # T-0601：对当前 agent 的机器可领性。agent 未给 / 卡上没有机器条件时
        # 保持 None + []（「不适用」），不要伪造成 True —— 那会让看板以为查过了。
        machine_ok, machine_reasons = None, []
        if agent is not None and machine_requirements_of(card):
            machine_ok, machine_reasons = machine_status_of(card, agent)
        return {
            "id": tid,
            "state": state,
            "card_state": str(card.get("state") or ""),
            "owner": owner,
            "result": str(res.get("status") or ""),
            "finished_at": str(res.get("finished_at") or ""),
            "title": str(card.get("title") or ""),
            "repo": str(card.get("repo") or ""),
            "priority": str(card.get("priority") or ""),
            **series_row_fields(card),
            # T-1377：FDE 卡附加字段 + discovery_ok/blocked_reason；老卡不加键。
            **(hive_fde.fde_row_fields(card) if hive_fde is not None else {}),
            # 机器硬条件（T-0600）：只读展示。老卡没有该字段 → {} / ""，
            # 别的列一个字都不变（`task list` 的文本输出也不显示这两列）。
            "machine": machine_requirements_of(card),
            "machine_text": machine_text_of(card),
            # T-0601：对当前 agent 的判定结果（None = 没问过 / 卡上没条件）
            "machine_ok": machine_ok,
            "machine_reasons": machine_reasons,
        }

    # -- 命令 -------------------------------------------------------------- #
    def cmd_assign(self, tid: str, agent: str) -> None:
        if claim_backend() == "store":
            store_assign(tid, agent)
            log(f"{tid} 已分派给 {agent}（store）")
            return
        self._assign_local(tid, agent)
        self.commit_and_push(f"assign {tid} -> {agent}",
                             self._card_commit_paths(tid, agent))
        log(f"{tid} 已分派给 {agent}")

    def cmd_accept(self, tid: str, agent: str) -> None:
        """接单：accept 模式下 AI 定时任务领走「派给我」的单。

        与 `cmd_take` 的区别：take 谁都能领（只要没人抢锁），accept 先校验派单
        对象，防止定时任务领走别人的卡；且无论 claim 后端是 git 还是 store，
        都在 Git 卡面写 `accepted_at` 留审计点（take 在 store 后端不写卡面）。
        """
        self.fetch()
        paths = iter_card_paths(self.dir, tid)
        if not paths:
            raise HiveError(f"没有任务 {tid}")
        p = paths[0]
        # 读纯卡面，绕开 store overlay 对 state/owner 的覆盖
        data, _body = parse_card(p)
        target = str(data.get("dispatched_to") or data.get("owner") or "").strip()
        if not target:
            raise HiveError(
                f"{tid} 还没派单给任何 agent（主控先 assign / dispatch）")
        if target != agent:
            raise HiveError(
                f"{tid} 派给了 {target}，不是 {agent}；不能接别人的单")
        if data.get("state") in ("done", "closed", "shelved", "blocked",
                                "conflict", "needs_review"):
            raise HiveError(f"{tid} 状态 {data['state']}，不能接单")
        if self.result_info(tid):
            raise HiveError(f"{tid} 已经有结果或已关闭")

        self.cmd_take(tid, agent)   # 抢 claim 租约 + 备好 worktree

        # 接单留痕：cmd_take 在 store 后端不写 Git 卡面，这里补上事实账。
        data2, body2 = parse_card(p)
        data2["accepted_at"] = iso()
        write_card(p, data2, body2)
        self.commit_and_push(f"accept {tid} -> {agent}",
                             self._card_commit_paths(tid, agent))
        log(f"{tid} 接单成功（{agent}），worktree 见上面的 take 输出")

    def cmd_close(self, tid: str, note: str = "", done: bool | None = None) -> None:
        """关闭任务：**有结果才算完成，没结果只算作废**。

        为什么分两种（T-0181 踩出来的）：看板「终止」按钮以前直接调 close，一张没跑完、
        没有任何 result 的卡也被标成 done —— 看板上和"真的做完了"长得一模一样，
        谁也分不清它是完成还是被掐掉了，而且备注只有两个字"看板操作"。
        现在：
          * 有 res/<tid> 结果 → state=done（真完成）
          * 没有结果（中途终止/放弃）→ state=closed（作废），备注强制带上现场
          * done= 显式指定可覆盖自动判定（给"没交 result 但人工认定完成"的特例）
        备注里一律记录：原状态、原 owner、有无结果、失败原因（若有），
        这样半年后回看也知道这张卡为什么停在这里。
        """
        # 不是 sync_main：close 只提交 tasks/<tid>.md + results/<tid>.json 两个指定
        # 路径，用 ff 合并对齐即可，不该被主仓里无关的未提交改动拦住（T-0136）
        self._sync_for_commit()
        card = self.card(tid)
        project = project_of(card)
        old_state = card.get("state") or "?"
        old_owner = card.get("owner") or ""
        explicit = done is not None
        # 口径统一（T-0324）：这里过去只读 origin/res/<tid>，而 land / status 用
        # result_info() 的三层回退；close 自己又会删掉 res 分支。于是同一张卡的
        # 第二次 close 必然读到 None → done=False → 把已完成的卡改判成 closed
        # （作废），424a99b cancel 就是这么来的。统一口径 + 终态幂等一起掐掉循环。
        res = self.result_info(tid)
        if done is None:
            done = res is not None

        # 终态幂等：重复 close / 重复 land 不许再写卡面、删分支或动 store。
        # 唯一例外是显式 --as-done 纠正一个被误判成 closed 的卡（人工纠错）。
        if old_state in ("done", "closed"):
            if not (explicit and done and old_state == "closed"
                    and res is not None):
                log(f"{tid} 已处于终态 {old_state}，close 幂等跳过"
                    f"（不重写卡面 / 不删分支 / 不动 store）")
                return
            log(f"{tid} 人工纠正：closed → done（有归档结果）")

        if res is not None:
            # 归档到 main：分支可以删，审计不会丢
            (self.dir / "results").mkdir(exist_ok=True)
            (self.dir / "results" / f"{tid}.json").write_text(
                json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        card["state"] = "done" if done else "closed"

        # 现场：这些信息不写进去，事后就再也拼不出来了
        facts = [f"原状态 {old_state}", f"owner {old_owner or '（无主）'}"]
        if res is None:
            facts.append("无结果（未提交 res 分支）")
        else:
            facts.append(f"结果 status={res.get('status') or '?'}")
            if res.get("error"):
                facts.append(f"失败原因：{str(res.get('error'))[:200]}")
        head = "关闭作废" if not done else "完成关闭"
        body = card["_body"] + (
            f"\n\n---\n\n**{head}（{iso()}）**：{note or '（未填原因）'}"
            f"\n\n> 现场：{'；'.join(facts)}\n")
        self.save_card(card, body)
        verb = "close" if done else "cancel"
        self.commit_and_push(f"{verb} {tid}" + (f": {note}" if note else ""),
                             [card_relpath(tid, project), f"results/{tid}.json"])
        # 收口：删掉 claim/res 分支，Gitea 分支列表里只剩进行中的任务
        for ref in (branch_ref("claim", tid, project), branch_ref("res", tid, project)):
            if rev_parse(self.dir, f"origin/{ref}"):
                try:
                    p = git_net(["push", "origin", f":refs/heads/{ref}"],
                                self.dir, check=False)
                except HiveError as e:
                    # 卡片已经 close 并推上去了，删分支只是收口；网络超时不能
                    # 反过来把一次成功的 close 报成失败。
                    log(f"删不掉 {ref}（{str(e).splitlines()[0]}），保留不影响结果")
                    continue
                if p.returncode == 0:
                    log(f"已删除分支 {ref}")
                else:
                    log(f"删不掉 {ref}（可能受保护），保留不影响结果")
        if claim_backend() == "store":
            store_close(tid, done=bool(done), note=note)
        else:
            cluster_release_lease(tid)
        clear_local_lease(tid)
        log(f"{tid} 已{'关闭（完成）' if done else '关闭（作废，卡面 state=closed）'}")

    def _store_mismatch_note(self, tid: str) -> str:
        """终态判断失败时补一句 store 侧实况（只读本机副本，读不到就沉默）。

        T-0535 的另一半：旧版 reopen 只改了 Git，会留下「Git ready、store done」
        的半状态 —— 人再跑 reopen 只会撞上「不是终态卡」，看不出真正的原因。
        这里把两侧不一致说明白，让人知道该先清 store，而不是去怀疑卡面。
        """
        if claim_backend() != "store":
            return ""
        store = local_store()
        if store is None:
            return ""
        try:
            row = store.task(tid) or {}
            state = str(row.get("state") or "")
            has_result = store.result_info(tid) is not None
        except Exception:  # noqa: BLE001  诊断提示不能反过来弄挂命令
            return ""
        if not (state in ("done", "closed") or has_result):
            return ""      # store 与 Git 都是活卡，两侧没分歧，不用补话
        return (f"；另外本机 store 里这张卡是 {state or '（空状态）'}"
                + ("、还留着陈旧结果" if has_result else "")
                + f" —— 两侧不一致（多半是旧版 reopen 只改了 Git）。先让总控清 store"
                  f"（store_retry({tid})），再决定重开还是重派")

    def cmd_reopen(self, tid: str, reason: str = "", who: str = "controller") -> None:
        """把已完成 / 已作废的卡拉回 ready（人工纠错用）。

        为什么需要：看板「终止」以前直接 close 成终态，终态又不可逆 —— T-0181 就这么
        丢的：一张没跑完的卡被关掉，想接着干只能手改文件。重开会清 owner、删
        claim/res 分支、撤掉归档结果（不撤 worker 会当成已完成），并在卡面留一条
        「谁在什么时候、为什么把卡从 X 拉回 ready」，别让纠错本身变成新的黑盒。

        store 模式（claim_backend=store）还要清 store 侧：只改 Git 卡面的话，
        leader store 里仍是 done + 归档结果，`hive_claim` 的 store 闸门会继续
        报「已关闭」（T-0497）。见 `store_reopen_reset`。两侧顺序是 store 先、
        Git 后：store 写不进去就整笔失败，Git 侧报错则把 store 退回原终态，
        不允许留下「Git ready、store done」的半状态。
        """
        self.fetch()
        card = self.card(tid)
        project = project_of(card)
        old = card.get("state") or "?"
        if old not in ("done", "closed"):
            raise HiveError(
                f"{tid} 当前是 {old}，只有已完成(done)/已作废(closed)的卡才需要重开；"
                f"在跑的卡请用 unassign（退回待领取）"
                + self._store_mismatch_note(tid))
        store_mode = claim_backend() == "store"
        if store_mode:
            # T-0535：store 先清、Git 后改。反过来的顺序一旦 store 写不进去，
            # 就会留下「Git ready、store 仍 done」——hive_claim 的 store 闸门
            # 继续报「已关闭」（T-0497 的实际现场，当时只能人工 store_retry）。
            try:
                store_reopen_reset(tid, card)
            except HiveError as exc:
                raise HiveError(
                    f"{tid} 的 store 侧清理失败（Git 卡面未改动，仍是 {old}）："
                    f"{exc}；确认本机集群 / leader store 可用后重试 "
                    f"hive reopen {tid}") from exc
        try:
            for ref in (branch_ref("res", tid, project), branch_ref("claim", tid, project)):
                if rev_parse(self.dir, f"origin/{ref}"):
                    git_net(["push", "origin", f":refs/heads/{ref}"],
                            self.dir, check=False)
                    log(f"已删除 {ref}")
            claim = self.claim_info(tid) or {}
            self._bump_fence(card, claim)
            clear_local_lease(tid)
            archived = self.dir / "results" / f"{tid}.json"
            extra = ""
            if archived.exists():
                archived.unlink()   # 原内容还在 git 历史里，工作区必须撤掉，否则被当成已完成
                extra = "，已撤掉归档结果（原文仍在 git 历史）"
            card["state"] = "ready"
            card["owner"] = None
            body = (card["_body"]
                    + f"\n\n---\n\n**重开（{iso()}，by {who}）**：从 {old} 拉回 ready"
                    + (f"；原因：{reason}" if reason else "")
                    + f"{extra}\n")
            self.save_card(card, body)
            self.commit_and_push(f"reopen {tid}" + (f": {reason}" if reason else ""),
                                 self._card_commit_paths(tid))
        except Exception as exc:                            # noqa: BLE001
            if not store_mode:
                raise
            # Git 侧没写成：把 store 退回原终态，别留单向半状态。
            try:
                store_reopen_rollback(tid, old)
            except Exception as exc2:                       # noqa: BLE001
                raise HiveError(
                    f"{tid} reopen 失败：Git 侧报错（{exc}）；store 回滚也失败"
                    f"（{exc2}）—— store 侧现在可能是 ready，先跑 "
                    f"hive cluster status / doctor 人工核对，别直接领卡") from exc
            raise HiveError(
                f"{tid} reopen 失败：Git 侧写回报错（{exc}）；store 已回滚为 "
                f"{old}，卡面未改动，修正原因后重试") from exc
        cluster_release_lease(tid)
        log(f"{tid} 已从 {old} 重开为 ready（未分配）")

    # -- 合入 / land ------------------------------------------------------- #
    def code_repo(self, repo_name: str) -> Path:
        """找本机代码仓路径（解析优先级与来源见 `resolve_repos`）。"""
        item = self.resolve_repos().get(repo_name) or {}
        path = (Path(str(item["path"]))
                if item.get("status") == "ok" and item.get("path") else None)
        if not path:
            detail = "；".join(item.get("notes") or [])
            raise HiveError(
                f"本机找不到代码仓 {repo_name!r} 的可用路径"
                + (f"（{detail}）" if detail else "")
                + f"；用 hive repo scan 看候选，或 hive repo bind {repo_name} <path> 指定")
        ok = (hive_repos.is_git_repo(path) if hive_repos is not None
              else bool(path.is_dir() and (path / ".git").exists()))
        if not ok:
            raise HiveError(f"本地代码仓不可用（不是 git 仓）: {path}")
        return path

    @staticmethod
    def _fence_of(info) -> int:
        try:
            return max(0, int((info or {}).get("fence") or 0))
        except (TypeError, ValueError):
            return 0

    def _bump_fence(self, card: dict, claim: dict | None = None) -> int:
        """回收/重派时把卡的 fence 推进一格：旧 result 的 fence 从此小于卡面值。

        没有这一步，旧 worker 在「校验通过 → 真正 push」的窗口里写进来的结果就
        无法事后分辨；有了单调 fence，land 一定能认出并拒绝它。
        """
        nxt = max(self._fence_of(card), self._fence_of(claim)) + 1
        card["fence"] = nxt
        return nxt

    def result_fenced(self, card: dict, res: dict | None) -> bool:
        """结果是不是「过期租约」写的：res.fence < card.fence 即判定为过期。"""
        if not isinstance(res, dict) or res.get("fence") is None:
            return False
        try:
            return int(res["fence"]) < self._fence_of(card)
        except (TypeError, ValueError):
            return False

    def landable(self) -> list[str]:
        """可以合入的卡：结果是 done、verify 全绿、还没 close、依赖都已 close。"""
        cards = self.cards()
        out = []
        for tid, c in cards.items():
            # 搁置卡不该被 land --all 顺手合入：它的结果已经被释放了，
            # 真要复活得由人显式 unshelve，不能靠自动流程绕过。
            if c.get("state") in ("done", SHELVED_STATE):
                continue
            res = self.result_info(tid)
            if not res or res.get("status") != "done":
                continue
            if self.result_fenced(c, res):
                continue
            if any(v.get("code") for v in (res.get("verify") or [])):
                continue
            if any((cards.get(d) or {}).get("state") != "done"
                   for d in (c.get("depends_on") or [])):
                continue
            out.append(tid)
        return sorted(out)

    def _pick_remote(self, repo: Path, branch_ref: str,
                     want: str | None = None) -> str:
        """决定这次 land 用哪个远端：显式指定优先，否则找分支实际落在哪个远端上。

        - `want` 给了就只认它（名字不存在直接报错，不静默回落 —— 手滑打错远端名
          却「成功了」，比失败更可怕）。
        - 没给就按 `code_remotes()` 的顺序**惰性探测**：先用 `git ls-remote` 只取
          `refs/heads/<branch_ref>` 这一条引用（不搬任何对象）判断分支在不在；
          命中后只对**这一个**远端做一次真正的 `fetch --prune`，其余远端到此为止。
          旧实现是每个远端都 `fetch --prune` 一遍，多远端大仓（worktree 多、对象多）
          会在探测阶段把内存吃光（T-0437：light 仓 3 远端 / 32 worktree /
          101.71 MiB packs，`hive land` 裸抛 MemoryError）。
        - 全都探测不到时退回首选远端，让上层照旧报「没有这个分支」，但报错里会带上
          真实远端清单；仍只对首选远端做一次 fetch，保持 base 引用不过期。
        - 探测失败的远端跳过并记一条日志：某个远端断网/没权限时，不该把整次 land
          堵死在它身上。
        - 探测/fetch 期间内存不足（`MemoryError` 及其近亲 `RecursionError`）不再裸抛：
          转成带 `--remote` 用法的 `HiveError`，并列出可用远端名（T-0437）。
        """
        remotes = code_remotes(repo)
        if not remotes:
            raise HiveError(
                "代码仓没有配置任何远端（git remote 为空）；请先 git remote add，"
                "或在有多远端的仓里用 --remote <名字> 指定")
        if want:
            if want not in remotes:
                raise HiveError(
                    f"代码仓没有远端 {want!r}；现有：{', '.join(remotes)}")
            try:
                git_net(["fetch", "--prune", want], repo)
            except (MemoryError, RecursionError):
                raise self._land_oom_hint(repo, remotes, f"fetch {want}") from None
            return want
        for name in remotes:
            try:
                probe = git_net(["ls-remote", "--heads", name,
                                 f"refs/heads/{branch_ref}"], repo, check=False)
            except HiveError as e:
                log(f"探测远端 {name} 失败（跳过）：{e}")
                continue
            except (MemoryError, RecursionError):
                raise self._land_oom_hint(
                    repo, remotes, f"ls-remote {name}") from None
            # 输出为空 = 命令跑通了但远端没有这条分支（ls-remote 的既定语义）；
            # 有输出说明分支就在这个远端上，此时才值得搬对象。
            if not (probe.stdout or "").strip():
                continue
            try:
                git_net(["fetch", "--prune", name], repo)
            except (MemoryError, RecursionError):
                raise self._land_oom_hint(
                    repo, remotes, f"fetch {name}") from None
            if name != remotes[0]:
                log(f"{branch_ref} 在 {name} 上（不在 {remotes[0]}），"
                    f"本次 land 用 {name}；要改就加 --remote")
            return name
        # 哪个远端都没有：仍对首选远端做一次真正的 fetch（与旧行为一致，保证 base
        # 引用不过期），再把「找不到分支」交回上层
        try:
            git_net(["fetch", "--prune", remotes[0]], repo)
        except (HiveError, MemoryError, RecursionError):
            pass
        return remotes[0]

    def _land_oom_hint(self, repo: Path, remotes: list[str], where: str) -> HiveError:
        """land 探测远端时内存不足：把裸 `MemoryError` 换成能照抄的 workaround。

        `MemoryError` 三个字既不说是哪一步、也不提远端，排查者第一反应会是
        「机器内存不够」或「仓库坏了」；而且真崩成进程级时连栈都拿不到
        （T-0437 现场）。提示里必须给出远端数、worktree 数、现成远端名和一条
        可直接照抄的 `--remote` 命令，否则下一个人还得再踩一次。
        """
        try:
            n_wt = len([ln for ln in
                        (git(["worktree", "list"], repo, check=False).stdout or "")
                        .splitlines() if ln.strip()])
        except Exception:  # noqa: BLE001 —— 提示用，统计失败不影响抛错
            n_wt = 0
        scale = f"这条仓有 {len(remotes)} 个远端"
        if n_wt:
            scale += f" / {n_wt} 个 worktree"
        example = "gitea" if "gitea" in remotes else remotes[0]
        return HiveError(
            f"合入失败：内存不足（{where} 时耗尽）。{scale}。"
            f"请改用 --remote <名字> 指定远端以跳过多远端探测，"
            f"例如：hive land <卡号> --remote {example}"
            f"（现有远端：{', '.join(remotes)}）")

    def land_one(self, tid: str, apply: bool = False, note: str = "",
                 remote: str | None = None) -> dict:
        """把一张已完成的任务分支合进代码仓 main，再 close。

        默认不推任何东西：先在临时 worktree 里把合入做一遍，这样冲突是**真的**冲突，
        不是靠猜。 dry-run 时装作合入完就收工（并把这个 worktree 拆掉）。

        `remote` 为 None 时自动探测（见 `_pick_remote`），显式给了就用它取分支 + 推 main。
        """
        plan: dict = {"task": tid, "repo": "", "branch": f"task/{tid}", "head": None,
                      "status": "blocked", "strategy": "", "problems": [],
                      "conflicts": [], "merged": False, "closed": False,
                      "remote": "", "hints": []}

        card = self.card(tid)
        plan["repo"] = card.get("repo") or ""
        target = card.get("base") or "main"
        res = self.result_info(tid) or {}

        if card.get("state") == "done":
            plan["problems"].append("已经 close 过了")
            return plan
        if card.get("state") == "closed":
            # 已作废的卡之前不拦：land 会在 main 上做一次空操作 merge，然后
            # 走 close —— 而 close 那时读不到已删除的 res 分支，会再 cancel
            # 一次，形成「越 land 越坏」的循环。
            plan["problems"].append(
                f"卡已作废（closed）：先 hive reopen {tid} 再 land；"
                f"不要对已合入的卡重复 land")
            return plan
        if card.get("state") == SHELVED_STATE:
            plan["problems"].append("卡已搁置，先 hive unshelve 才能合入")
            return plan
        if not res:
            plan["problems"].append("还没有结果")
            return plan
        if res.get("status") != "done":
            plan["problems"].append(f"结果是 {res.get('status')!r}，不是 done")
            return plan
        if self.result_fenced(card, res):
            plan["problems"].append(
                f"结果由过期租约写入（fence {res.get('fence')} < 卡面 "
                f"{self._fence_of(card)}），拒绝合入；请 retry 让当前持有者重跑")
            plan["status"] = "fenced"
            return plan
        bad = [str(v.get("cmd")) for v in (res.get("verify") or []) if v.get("code")]
        if bad:
            plan["problems"].append("verify 未全绿: " + " | ".join(bad))
            return plan
        missing = [d for d in (card.get("depends_on") or [])
                   if (self.cards().get(d) or {}).get("state") != "done"]
        if missing:
            plan["problems"].append("依赖未 close: " + ", ".join(missing))
            return plan

        repo_name = card.get("repo") or ""
        try:
            repo = self.code_repo(repo_name)
        except HiveError as e:
            plan["problems"].append(str(e))
            return plan

        try:
            remote_name = self._pick_remote(repo, f"task/{tid}", remote)
        except HiveError as e:
            plan["problems"].append(str(e))
            return plan
        # 远端一旦定下，取分支、算 base、推 main 全都跟着它走，不能一半 origin
        # 一半 gitcode（那样会把 A 远端的提交推到 B 远端的 main 上）
        plan["remote"] = remote_name
        base, branch = f"{remote_name}/{target}", f"{remote_name}/task/{tid}"
        base_head = rev_parse(repo, base)
        task_head = rev_parse(repo, branch)
        if not task_head:
            recorded = str(res.get("head") or "")[:12]
            plan["problems"].append(
                f"代码仓里没有 {branch} 分支（远端 "
                f"{', '.join(code_remotes(repo)) or '无'} 都找过了）："
                f"请交付机补推 git push <远端> "
                f"{recorded}:refs/heads/task/{tid}"
                f"（结果记录的 head={recorded or '无'}）；"
                f"分支只在别的远端上时用 --remote 点名")
            return plan
        if task_head == base_head:
            # task 分支与 base 一致：代码已在 main。两种来源都要补 close：
            #   1) 零改动复核卡（目标状态早已在 main，submit 靠 allow_empty_diff 放行）；
            #   2) 上次 land push 到了远端但 close 没走完（典型：push 超时没收到回执）。
            # 不能只说"无需合入"就 return，否则看板永远卡在"待合入"列，要人手工
            # 改卡面（T-0211 踩过）。提示语必须把两种来源都点出来 —— 只写"上次 push
            # 超时"会让复核卡的收尾记录误导排查方向（T-0279 现场就是这样）。
            if card.get("state") in IN_FLIGHT_STATES:
                plan["head"] = task_head
                plan["merged"] = True
                try:
                    self.cmd_close(tid, note=note or f"land {tid}（补 close）")
                    plan["closed"] = True
                    plan["status"] = "landed"
                    plan["problems"].append(
                        f"代码已在 {target}，卡面补 close（分支与 {target} 一致："
                        f"零改动复核卡，或上次 push 超时未收回执）")
                except HiveError as e:
                    plan["status"] = "merged-not-closed"
                    plan["problems"].append(
                        f"代码已在 {target}，但关卡失败：{e}。"
                        f"跑 hive close {tid} 收尾")
                self._after_land(plan)
                return plan
            plan["problems"].append(f"已经合进 {target} 了（内容一致，无需合入）")
            return plan

        # 接线 T-0205 的 land 前置自洽校验：这道防线以前只有测试在调，
        # 生产里从没跑过，于是「结果 done 但代码在另一棵树 / 零改动」的卡
        # 要一路走到 merge 才暴露。放在「分支与 base 一致」的特例之后，
        # 免得把零改动复核卡误判成无改动。
        guard_ok, guard_err = guard_land_self_consistency(
            repo, tid, base, res, bool(card.get("allow_empty_diff")),
            task_ref=f"{remote_name}/task/{tid}")
        if not guard_ok:
            plan["status"] = "blocked"
            plan["problems"].append(guard_err)
            return plan

        wt = DEFAULT_STATE / "land" / tid
        try:
            remove_worktree_dir(repo, wt)
            wt.parent.mkdir(parents=True, exist_ok=True)
            git(["worktree", "add", "-B", f"land/{tid}", str(wt), base], repo)
            # merge 要建 commit，临时 worktree 里不一定有 git 身份 —— 显式带上 IDENT，
            # 别指望环境的 user.name（CI / 容器里经常没有）
            try:
                git([*IDENT, "merge", "--ff-only", "--no-edit", branch], wt)
                plan["strategy"] = "ff"
            except HiveError:
                git(["merge", "--abort"], wt, check=False)
                m = git([*IDENT, "merge", "--no-edit", "--no-ff", branch], wt, check=False)
                if m.returncode != 0:
                    conflicts = [l.strip() for l in git(
                        ["diff", "--name-only", "--diff-filter=U"], wt,
                        check=False).stdout.splitlines() if l.strip()]
                    if conflicts:
                        plan["status"] = "conflict"
                        try:
                            self._set_state(
                                tid, "conflict",
                                f"land 合并冲突（{len(conflicts)} 个文件），需人工解决",
                                "land", keep_owner=True)
                            plan["state_set"] = "conflict"
                        except HiveError as e:
                            log(f"{tid} 标记 conflict 失败：{e}")
                        plan["conflicts"] = conflicts
                        plan["problems"].append(
                            f"合并冲突（{len(conflicts)} 个文件）："
                            + ", ".join(conflicts[:8]))
                    else:
                        # 不是文件冲突（比如 git 身份缺失、目标被锁），把 git 的话带出来
                        plan["status"] = "failed"
                        tail = " | ".join(
                            (m.stdout + m.stderr).strip().splitlines()[-3:])
                        plan["problems"].append(f"合并失败: {tail}")
                    return plan
                plan["strategy"] = "merge"
            plan["head"] = rev_parse(wt, "HEAD")
            if not apply:
                plan["status"] = "would-merge"
                return plan
            try:
                git_net(["push", remote_name,
                         f"{plan['head']}:refs/heads/{target}"], repo)
            except HiveError as e:
                if getattr(e, "timed_out", False):
                    # push 超时 ≠ 没推上去：git 经常在远端已更新、但本地进程被
                    # NET_TIMEOUT 杀掉没收到回执。fetch 一次再比 <remote>/<target>，
                    # 到了就当成功继续 close；真没到才判 failed（T-0211 踩过）。
                    try:
                        git_net(["fetch", remote_name], repo)
                    except HiveError:
                        pass
                    if rev_parse(repo, base) == plan["head"]:
                        log(f"{tid} push 超时但远端已到 {plan['head'][:8]}，继续 close")
                        plan["problems"].append(
                            f"push {target} 超时但远端已确认到 "
                            f"{plan['head'][:8]}，继续关闭")
                    else:
                        plan["status"] = "failed"
                        plan["problems"].append(
                            f"推送 {target} 超时且远端未到：{e}")
                        return plan
                else:
                    plan["problems"].append(
                        f"推送 {target} 失败（可能别人刚推过）: {e}")
                    return plan
            plan["merged"] = True
        finally:
            remove_worktree_dir(repo, wt)
            git(["branch", "-D", f"land/{tid}"], repo, check=False)

        try:
            self.cmd_close(tid, note=note or f"land {tid}")
        except HiveError as e:
            # 合入已经推上去了：必须说清"代码合入了、只是卡片没关成"，并给出收尾命令，
            # 不能裸抛同步错误让人以为整个 land 失败（T-0133/T-0135 都被这个坑过）
            plan["merged"] = True
            plan["status"] = "merged-not-closed"
            plan["problems"].append(
                f"合入已推入 {target}，但关卡失败：{e}。"
                f"处理好协调仓的未提交改动后跑 hive close {tid} 收尾")
            self._after_land(plan)
            return plan
        plan["closed"] = True
        plan["status"] = "landed"
        others = [r for r in code_remotes(repo) if r != remote_name]
        if others:
            # 只推一个远端是刻意的（不替用户决定往哪几台机器写）；但另外几个远端
            # 的 main 就停在旧位置了 —— 说清楚，并直接给出可粘贴的命令。
            plan["hints"].append(
                f"只推了 {remote_name}；{', '.join(others)} 的 {target} 仍停在旧位置。"
                f"要一并对齐：git push <远端> "
                f"{str(plan.get('head'))[:12]}:refs/heads/{target}")
        self._after_land(plan)
        return plan

    def _after_land(self, plan: dict) -> None:
        """land 之后：本机主检出立即同步 + 向集群发 repo.updated（P0）。"""
        tid = str(plan.get("task") or "")
        repo_name = str(plan.get("repo") or "")
        repos_by_name: dict[str, str] = {}
        if repo_name and plan.get("head"):
            repos_by_name[repo_name] = str(plan["head"])
        local = self.repos()
        # 协调仓的逻辑名：优先用本机 agent 配置里指向 self.dir 的那个名字，
        # 找不到才退回 "hive"（跨机事件靠这个名字匹配，不能直接用目录名）。
        hive_name = next(
            (str(name) for name, path in local.items()
             if Path(path).expanduser().resolve() == self.dir.resolve()),
            "hive")
        try:
            hive_sha = rev_parse(self.dir, "HEAD")
            if hive_sha:
                repos_by_name[hive_name] = hive_sha
        except Exception:  # noqa: BLE001
            pass
        repos = [{"name": name, "sha": sha}
                 for name, sha in repos_by_name.items()]
        # 协调仓刚被 close 推过，本地 HEAD 就是最新；不再 fetch，避免 land --all
        # 时每张卡都拉一次 hive 仓。事件里仍带 hive，别的机器按需 ff。
        for name in dict.fromkeys(x for x in (repo_name,) if x):
            path = local.get(name)
            if path is None:
                continue
            try:
                res = self._sync_one_repo(name, Path(path))
                log(f"[land] {tid} 本机同步 {name}: {res.get('status')}")
            except Exception as exc:  # noqa: BLE001
                log(f"[land] {tid} 本机同步 {name} 失败（忽略）: {exc}")
        if repos and not cluster_publish_event(
                "repo.updated", task=tid, data={"repos": repos}):
            log(f"[land] {tid} 集群不可用，repo.updated 未发出（等各机补偿）")

    def cmd_land(self, tid: str | None = None, apply: bool = False, note: str = "",
                 all_tasks: bool = False, as_json: bool = False, limit: int | None = None,
                 remote: str | None = None):
        self.fetch()
        if not tid and not all_tasks:
            raise HiveError("land 需要给任务号，或加 --all")
        if all_tasks:
            targets = self.landable()
            if limit:
                targets = targets[:int(limit)]
        else:
            if tid not in self.cards():
                raise HiveError(f"没有任务 {tid}")
            targets = [tid]
        if not targets:
            log("没有可以合入的卡")
            results = []
        else:
            results = [self.land_one(t, apply=apply, note=note, remote=remote)
                       for t in targets]
        if as_json:
            print(json.dumps(results if all_tasks else results[0],
                             ensure_ascii=False, indent=2))
            return results if all_tasks else (results[0] if results else None)
        for r in results:
            self._print_land(r, apply)
        return results if all_tasks else (results[0] if results else None)

    @staticmethod
    def _print_land(r: dict, apply: bool) -> None:
        tag = {"landed": "已合入并关闭", "would-merge": "可以合入（dry-run，没动）",
               "merged-not-closed": "已合入但未关闭（需补 hive close）",
               "conflict": "合入冲突（git 合并冲突）", "failed": "合入失败",
               "blocked": "不满足合入条件"}.get(r["status"], r["status"])
        extra = f" [{r['strategy']}]" if r.get("strategy") else ""
        where = f" remote={r['remote']}" if r.get("remote") else ""
        print(f"{r['task']}  {tag}{extra}{where}  branch={r['branch']}  "
              f"head={r.get('head') or '-'}")
        for p in r["problems"]:
            print(f"    问题: {p}")
        for c in r["conflicts"]:
            print(f"    冲突文件: {c}")
        for h in r.get("hints") or []:
            print(f"    提示: {h}")
        if r["status"] == "would-merge":
            print("    加 --apply 真的合入")

    # -- 自动分派 / 体检 / 统计 ------------------------------------------- #
    def agents(self) -> dict[str, dict]:
        out = {}
        for p in sorted((self.dir / "agents").glob("*.json")):
            try:
                cfg = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            out[cfg.get("name") or p.stem] = cfg
        return out

    def _repo_inputs(self) -> tuple[dict[str, Path], set[str]]:
        """所有 agent 声明的仓名；本机 agent（host 匹配）的路径单独一份。

        注意这里**只收本机 agent 的路径**：别的机器声明的路径不能当本机的
        候选，否则会重演「sync 到别的机器的目录」那类错误。
        """
        here = current_host()
        agents = self.agents()
        ordered = sorted(agents.items(),
                         key=lambda kv: 0 if agent_host(kv[1]) == here else 1)
        local: dict[str, Path] = {}
        names: set[str] = set()
        for _name, cfg in ordered:
            for name, path in (cfg.get("repos") or {}).items():
                names.add(name)
                if agent_host(cfg) == here and name not in local:
                    local[name] = Path(str(path)).expanduser()
        return local, names

    def _controller_repo_paths(self) -> dict[str, Path]:
        """主控替本机记的路径（协调仓 repo-paths.json 的 host 段）。

        本机没有 agent 节点（或本机 agent 没登记这个仓）时，主控可以在任意
        一台机器上 `hive repo remember --host <本机> --repo name=path` 替它记住。
        只读当前 host 那一段：其它机器的路径与本机无关。
        """
        p = self.dir / "repo-paths.json"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        hosts = data.get("hosts") if isinstance(data, dict) else None
        if not isinstance(hosts, dict):
            return {}
        sec = hosts.get(current_host())
        if not isinstance(sec, dict):
            return {}
        out: dict[str, Path] = {}
        for name, val in sec.items():
            if isinstance(val, dict):
                val = val.get("path")
            if val:
                out[str(name)] = Path(str(val)).expanduser()
        return out

    def _repo_extra_roots(self) -> list[Path]:
        """协调仓 config.json 里声明的额外工作区（可选）。"""
        try:
            cfg = json.loads((self.dir / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(cfg, dict):
            return []
        ws = cfg.get("workspace") or cfg.get("workspaces") or ""
        if isinstance(ws, str):
            ws = [x for x in re.split(r"[;,]", ws) if x.strip()]
        return [Path(str(x)).expanduser() for x in ws]

    def resolve_repos(self) -> dict[str, dict]:
        """解析本机每个逻辑仓：可用路径、来源、是否强匹配、候选、备注。

        优先级（先本地后共享，详见 hive_repos.py）：
        环境变量 > 本机记忆 > 本机 agent > 协调仓自身 > 工作区扫描
        > 主控记忆。得不出唯一答案时 **不猜**，返回 ambiguous/missing，
        由调用方问用户或提示 `hive repo bind`。
        """
        cached = getattr(self, "_repo_resolution", None)
        if cached is not None:
            return cached

        if hive_repos is None:              # 残缺部署：老逻辑兜底
            out = self._legacy_repos()
            res = {n: {"name": n, "path": str(p), "source": "legacy",
                       "verified": False, "status": "ok",
                       "candidates": [], "notes": []}
                   for n, p in out.items()}
            self._repo_resolution = res
            return res

        local, names = self._repo_inputs()
        store = hive_repos.BindingStore(host=current_host())
        names |= set(store.all())           # 记忆里有、agent 已删的仓也要解析
        controller = self._controller_repo_paths()
        names |= set(controller)            # 主控替本机记的仓（本机没有 agent）
        res = hive_repos.resolve_all(
            names, hive_dir=self.dir, local_paths=local,
            controller=controller, bindings=store,
            extra_roots=self._repo_extra_roots())

        # 扫描确认的路径写进本机记忆：下次不用再扫，也不再依赖扫描顺序。
        for name, item in res.items():
            if item.get("status") == "ok" and item.get("source") == "workspace-scan":
                try:
                    store.set(name, item["path"],
                              remote=hive_repos.remote_url(item["path"]),
                              source="scan")
                except OSError as e:
                    item["notes"].append(f"未能写入本机记忆：{e}")
        self._repo_resolution = res
        return res

    def _legacy_repos(self) -> dict[str, Path]:
        """没有 hive_repos.py 时的旧解析（host 优先 + 存在即用）。"""
        here = current_host()
        agents = self.agents()
        ordered = sorted(agents.items(),
                         key=lambda kv: 0 if agent_host(kv[1]) == here else 1)
        out: dict[str, Path] = {}
        fallback: dict[str, Path] = {}
        for _name, cfg in ordered:
            for name, path in (cfg.get("repos") or {}).items():
                if name in out:
                    continue
                p = Path(path)
                fallback.setdefault(name, p)
                if p.exists():
                    out[name] = p
        for name, p in fallback.items():
            out.setdefault(name, p)
        return out

    def repos(self) -> dict[str, Path]:
        """{仓名: 本机可用路径}。

        解析不出来的仓不会出现在这里（旧逻辑会硬塞别的机器的路径，正是
        「错误的包信息」的来源）。调用方需要区分「没登记」和「本机找不到」
        时用 `resolve_repos()` 拿来源与候选。
        """
        out: dict[str, Path] = {}
        for name, item in self.resolve_repos().items():
            if item.get("status") == "ok" and item.get("path"):
                out[name] = Path(str(item["path"]))
        return out

    def _load_counts(self, cards: dict) -> dict[str, int]:
        # 已分派但还没 claim 的也要算负载，否则 dispatch 会把同一台机器塞爆
        load: dict[str, int] = {}
        for tid, c in cards.items():
            # 只扫在飞的卡，别为几百张历史卡逐个 git show
            if c.get("state") not in IN_FLIGHT_STATES:
                continue
            if self.result_info(tid):
                continue
            claim = self.claim_info(tid)
            if claim:
                a = claim.get("agent") or "?"
            elif c.get("state") == "assigned" and c.get("owner"):
                a = c["owner"]
            else:
                continue
            load[a] = load.get(a, 0) + 1
        return load

    @staticmethod
    def _path_overlap(x: str, y: str) -> bool:
        """两条路径声明是否相互覆盖（含父子目录）。"""
        nx, ny = x.strip().rstrip("/"), y.strip().rstrip("/")
        if not nx or not ny:
            return True          # 空串等于「任何地方」
        if nx == ny:
            return True
        return nx.startswith(ny + "/") or ny.startswith(nx + "/")

    def _paths_conflict(self, a, b, a_locks=None, b_locks=None) -> bool:
        """两张卡声明的 paths / locks 会不会打架。

        判定顺序：

        1. **双方都声明了非空 `locks`**（文件级锁）→ 交给 `conflict._locks_conflict`
           按精确文件集合判：`src/a.py` 与 `src/b.py` 不冲突，`src/` 与 `src/a.py` 冲突。
        2. **否则回退旧规则**（向后兼容，旧卡行为一字不变）：任一方没声明 paths 就算
           冲突（未声明 = 可能改任何地方）；都声明了就按目录前缀重叠判（`_path_overlap`）。

        注意「保守优先」没被削弱：只有**两张卡都主动写了 `locks`** 才走精确逻辑，
        少写一方仍然是保守冲突 —— 否则少写个字段就能绕过并发保护。
        """
        if conflict is None:
            if a_locks or b_locks:
                raise HiveError(
                    "任务卡用了 locks 字段，但 hive.py 同目录下没有 conflict.py；"
                    "把 conflict.py 一起拷过来（或删掉卡上的 locks 改回 paths）")
            la, lb = [], []
        else:
            la = conflict.normalize_locks(a_locks)
            lb = conflict.normalize_locks(b_locks)
        if la and lb:
            return conflict._locks_conflict(la, lb)
        pa = [p for p in (a or []) if str(p).strip()]
        pb = [p for p in (b or []) if str(p).strip()]
        if not pa or not pb:
            return True
        return any(self._path_overlap(x, y) for x in pa for y in pb)

    def _in_flight(self, cards: dict) -> list[tuple[str, dict]]:
        """在飞的卡：已 assigned/running 且还没有结果。"""
        out = []
        for tid, c in cards.items():
            if c.get("state") not in IN_FLIGHT_STATES:
                continue
            if self.result_info(tid):
                continue
            out.append((tid, c))
        return out

    def dep_done(self, dep: str) -> bool:
        res = self.result_info(dep)
        return bool(res and res.get("status") == "done")

    def _dispatch_ttl_minutes(self) -> int:
        """推送标记的 TTL（分钟）：TTL 内刚推过的卡不再重复派。

        可读环境变量 `HIVE_DISPATCH_TTL_MINUTES`，默认 60。
        写成方法是为了能在测试里用 monkeypatch / 环境变量钉住，不在模块层读一次。
        """
        raw = (os.environ.get("HIVE_DISPATCH_TTL_MINUTES") or "").strip()
        try:
            return max(0, int(raw)) if raw else 60
        except ValueError:
            return 60

    def _dispatch_unclaimed_minutes(self, card: dict | None = None) -> int:
        """「派发出去多久没人领」的快速回收阈值（分钟），默认 10。

        和 `orphan_grace`（45 分钟，管「领了但死了」）是两件事：
        这里回收的是 **从没被 claim 过** 的卡，10 分钟足够常驻 worker 反应。

        **accept 模式例外（2026-11-07）**：这类 agent 靠定时任务（默认每小时一轮）
        来接单，10 分钟窗口会在它醒来之前把单收走。所以按派单对象查 agent 配置的
        `accept_window_minutes`（缺省 180），并至少不小于全局 base。
        **manual / verify（2026-11-11）**：同样不是常驻 worker，窗口至少放宽到
        `DEFAULT_MANUAL_OFFER_MINUTES`（60 分钟），只有 exec 才用 10 分钟快速通道。
        可读 `HIVE_DISPATCH_UNCLAIMED_MINUTES` / `HIVE_ACCEPT_WINDOW_MINUTES`。
        写成方法是为了测试能钉住，不在模块层读一次。
        """
        raw = (os.environ.get("HIVE_DISPATCH_UNCLAIMED_MINUTES") or "").strip()
        try:
            base = max(0, int(raw)) if raw else 10
        except ValueError:
            base = 10
        if card is None:
            return base
        target = str(card.get("dispatched_to") or card.get("owner") or "").strip()
        if not self._is_accept_offer(card):
            # manual / verify 这类靠人 or 定时任务来接单的 agent，10 分钟
            # 窗口同样太短；只有常驻 exec worker 才按快速通道回收。
            cfg = (self.agents() or {}).get(target) or {}
            mode = cfg.get("mode") or ("manual" if cfg.get("manual") else "exec")
            if mode != "exec":
                return max(base, DEFAULT_MANUAL_OFFER_MINUTES)
            return base
        cfg = (self.agents() or {}).get(target) or {}
        win = cfg.get("accept_window_minutes")
        if win in (None, ""):
            win = (os.environ.get(ACCEPT_WINDOW_ENV) or
                   DEFAULT_ACCEPT_WINDOW_MINUTES)
        try:
            return max(base, int(win))
        except (TypeError, ValueError):
            return max(base, DEFAULT_ACCEPT_WINDOW_MINUTES)

    def _is_accept_offer(self, card: dict) -> bool:
        """这张卡是不是「派给 accept 模式 agent、等它定时来接」的单。"""
        target = str(card.get("dispatched_to") or card.get("owner") or "").strip()
        if not target:
            return False
        cfg = (self.agents() or {}).get(target) or {}
        mode = cfg.get("mode") or ("manual" if cfg.get("manual") else "exec")
        return mode == "accept"

    def _store_state_conflict(self, card: dict) -> str | None:
        """store 模式下派发前校验：store 的 state 与 Git 卡面不一致就返回跳过原因。

        store 记运行时状态，Git 卡面是派发依据。两者不一致时 `store_assign`
        写下去也没意义 —— agent 来 claim 时 CAS 过不去（T-0196 现场：
        卡面 ready、store 还是 blocked，卡停在「已分派无人领」）。
        返回 None 表示「没发现问题」或「当前不是 store 后端」。
        """
        if claim_backend() != "store":
            return None
        store = local_store()
        if store is None:
            return None
        try:
            row = store.task(str(card.get("id") or ""))
        except Exception:  # noqa: BLE001 —— 读 store 失败不该把整轮 dispatch 打死
            return None
        if not isinstance(row, dict):
            return None
        store_state = str(row.get("state") or "").strip().lower()
        card_state = str(card.get("state") or "").strip().lower()
        if not store_state or not card_state or store_state == card_state:
            return None
        return (f"store 状态与卡面不一致（卡面 {card_state} / store {store_state}），"
                f"派下去也 claim 不到，跳过")

    def dispatch_repos(self) -> set[str]:
        """允许被 dispatch 的代码仓白名单。

        默认只有 `hive`（其它代码仓的 worktree/合并约定还没收口，见 T-0101/T-0133）。
        需要派别的仓时显式开：`HIVE_DISPATCH_REPOS=hive,light`。
        写成方法而不是模块级常量，方便测试用环境变量钉住。
        """
        raw = (os.environ.get("HIVE_DISPATCH_REPOS") or "").strip()
        if not raw:
            return {"hive"}
        return {r.strip() for r in raw.split(",") if r.strip()}

    def _assign_local(self, tid: str, agent: str) -> None:
        """本地分派：写卡面 assigned/owner + 收件箱信号。

        T-0220：同时写 `dispatched_to` / `dispatched_at`。
        以前只写 state/owner，`is_dispatch_candidate()` 看不出「刚派过」，
        于是卡被 `unassign` 回 ready 之后，下一轮 orchestrate（180s）立刻又派给
        同一个 agent —— T-0196 现场 3 分钟被连派 3 次，每次都没人领。
        两个时间戳用同一个 stamp，保证卡面 `dispatched_at` 与 inbox
        `assigned_at` 完全对齐（看门狗只读一处也不会差几秒）。
        """
        stamp = iso()
        self.agent(agent)  # 校验已登记
        card = self.card(tid)
        card["state"] = "assigned"
        card["owner"] = agent
        card["dispatched_to"] = agent
        card["dispatched_at"] = stamp
        self.save_card(card)
        inbox = self.dir / "inbox" / agent
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"{tid}.md").write_text(
            f"# {tid} -> {agent}\n\n"
            f"assigned_at: {stamp}\n\n"
            f"任务卡：`{card_relpath(tid, project_of(card))}`\n",
            encoding="utf-8",
        )

    def cmd_dispatch(self, apply: bool = False, limit: int | None = None,
                     only_agent: str | None = None, as_json: bool = False,
                     max_per_repo: int | None = None,
                     dry_run: bool = False,
                     only_host: str | None = None) -> None:
        # --dry-run 与默认行为一致；即使同时给了 --apply，也以 dry-run 为准
        apply = bool(apply) and not bool(dry_run)
        self.fetch()
        cards = self.cards()
        agents = self.agents()
        if not agents:
            raise HiveError("还没有登记任何 agent")
        if max_per_repo is None:
            try:
                max_per_repo = int(os.environ.get("HIVE_MAX_PER_REPO")
                                   or DEFAULT_MAX_PER_REPO)
            except ValueError:
                max_per_repo = DEFAULT_MAX_PER_REPO
        max_per_repo = max(1, int(max_per_repo or DEFAULT_MAX_PER_REPO))
        load = self._load_counts(cards)
        # 并发锁的粒度是 paths，不是 repo：同一 repo 里改互不相干目录的卡可以同时跑。
        # （自举阶段 hive 是唯一在开发的仓，按 repo 计数等于全串行）
        occupied = [(tid, c) for tid, c in self._in_flight(cards)]
        # needs_review / conflict / blocked 都跳过：要么等人、要么等资源、要么等解冲突
        ready = [c for c in cards.values()
                 if c.get("state") == "ready" and not c.get("owner")]
        # —— T-0188：TTL 内已推送过的卡不再重复派（避免重复通知同一个 agent）。
        # 旧卡没有 dispatched_to 字段，is_dispatch_candidate 对它们恒为 True，行为不变。
        dispatch_ttl = self._dispatch_ttl_minutes()
        ttl_cached: list[tuple[str, str]] = []
        still_ready = []
        for c in ready:
            if dt is not None and not dt.is_dispatch_candidate(
                    c, dispatched_ttl_minutes=dispatch_ttl):
                ttl_cached.append((c["id"],
                                   f"刚推送过（TTL {dispatch_ttl} 分钟内不重复派）"))
                continue
            still_ready.append(c)
        ready = still_ready
        ready.sort(key=lambda c: (PRIORITY_ORDER.get(c.get("priority"), 9), c["id"]))

        # T-0890：声誉影子。开关关着就是 None，逐卡零开销（不读盘、不算分）。
        shadow = RepShadow() if rep_shadow_enabled() else None
        plan: list[tuple[dict, str, str]] = []
        skipped: list[tuple[str, str]] = []
        planned = dict(load)
        for c in ready:
            if limit and len(plan) >= limit:
                skipped.append((c["id"], f"超出本次 --limit {limit}"))
                continue
            # T-1378：FDE 卡 Discovery 未签字直接跳过（不推送、不算失败、不占租约）。
            _fde_reason = (hive_fde.fde_block_reason(c)
                           if hive_fde is not None else "")
            if _fde_reason:
                skipped.append((c["id"], _fde_reason))
                log(f"{c['id']} 未通过 Discovery 签字门禁，跳过派发：{_fde_reason}")
                continue
            # T-0220：连续派发无人领取的卡不再自动派，交给人工判断（见 watchdog）。
            miss = _int_or_zero(c.get("dispatch_miss"))
            if miss >= DISPATCH_MISS_BLOCK_AT:
                skipped.append(
                    (c["id"],
                     f"连续 {miss} 次派发无人领取，转人工（不再自动派发）"))
                log(f"{c['id']} 连续 {miss} 次派发无人领取，跳过自动派发")
                continue
            # T-0602：本机产物卡（manual: true）不参与普通派单竞争。条件都满足也
            # 没有意义 —— 结果物只在那一台机器上。要派就用 `dispatch --agent <属主>`。
            if c.get("manual") and not only_agent:
                skipped.append(
                    (c["id"],
                     "指定 agent 接单（manual 卡不参与自动派单；"
                     "用 dispatch --agent <属主> 或 hive take 领取）"))
                continue
            # T-0220：store 模式下先核对 store 的 state 与 Git 卡面 —— 不一致时
            # claim 的 CAS 注定失败（T-0196：卡面 ready、store 还是 blocked），
            # 与其派一张领不走的卡，不如跳过后记一行日志。
            stale_store = self._store_state_conflict(c)
            if stale_store:
                skipped.append((c["id"], stale_store))
                log(f"{c['id']} 跳过派发：{stale_store}")
                continue
            repo = c.get("repo") or ""
            # 派发白名单：默认只有 hive 仓（其它代码仓的 worktree/合并约定还没收口）。
            # 要用别的仓（如 light 的语言缺陷修复），显式开：
            #   HIVE_DISPATCH_REPOS=hive,light hive dispatch --apply
            # 卡片所在仓仍必须被某个 agent 登记过，否则 _assign 那层会挡住。
            if repo not in self.dispatch_repos():
                skipped.append(
                    (c["id"],
                     f"仓 {repo or '未填'} 不在派发白名单（当前 {','.join(sorted(self.dispatch_repos()))}；"
                     f"用 HIVE_DISPATCH_REPOS 扩展）"))
                continue
            missing = [d for d in (c.get("depends_on") or []) if not self.dep_done(d)]
            if missing:
                skipped.append((c["id"], "依赖未就绪: " + ", ".join(missing)))
                continue
            needs = set(c.get("needs") or [])
            # T-0803：派不出去的原因要三分。先按全量词表判断「这个词根本没人
            # 声明」，再区分「有人能做但全是 manual」和「仓没人登记」。
            vocab = needs_vocabulary(agents)
            unknown_needs = sorted(n for n in needs if n not in vocab)
            repo_registered = [n for n, a in agents.items()
                               if repo in (a.get("repos") or {})]
            cands: list[str] = []
            blocked: list[str] = []
            repo_blocked: list[str] = []
            cap_lacked: dict[str, list[str]] = {}
            manual_blocked: list[str] = []
            capable_agents: list[str] = []
            # T-0601：机器硬条件在**能力软匹配之前**先硬过滤。不满足的 agent
            # 直接不进候选集（不是降权）—— 机器不合格时「能力匹配」毫无意义，
            # 派过去只会让那台机器领走再吐回来。总控不下场调度，这里只缩小
            # 「可见候选集」这条边界不越。
            machine_skip: list[str] = []
            for name, a in agents.items():
                if only_agent and name != only_agent:
                    continue
                if only_host and agent_host(a) != only_host.strip().lower():
                    blocked.append(
                        f"机器不匹配（{name} 在 {agent_host(a) or '未标注'}，要 {only_host}）")
                    continue
                if c.get("agent") and name != c.get("agent"):
                    continue
                # 机器硬条件：不满足的 agent 连「能力是否匹配」都不再问。
                m_ok, m_reasons = machine_status_of(c, a)
                if not m_ok:
                    machine_skip.append(f"{name}（" + "；".join(m_reasons) + "）")
                    continue
                if repo not in (a.get("repos") or {}):
                    repo_blocked.append(name)
                    continue
                # abilities 是新的能力注册表；capabilities 继续兼容旧配置
                have = set(a.get("abilities") or []) | set(a.get("capabilities") or [])
                lack = needs - have
                if lack:
                    cap_lacked[name] = sorted(lack)
                    continue
                # T-0344：卡面 `verify_requires` 声明判据需要的运行环境。
                # 只拦「机器自己写了没有该能力」的情况，没声明的一律放行，
                # 免得新字段把现有队列一次性全卡死。
                soft_lack = verify_requires_lack(a, c)
                if soft_lack:
                    blocked.append(
                        f"判据环境不匹配（{name} 显式声明缺 "
                        f"{', '.join(sorted(soft_lack))}，本卡 verify_requires 需要）")
                    continue
                capable_agents.append(name)
                mode = a.get("mode") or ("manual" if a.get("manual") else "exec")
                # T-0259：manual 默认仍不自动派，但显式写 `dispatchable: true`
                # 的例外。这类机器上有常驻 worker 会在收件箱里接活（建 worktree、
                # 写 .hive/task.md、弹 IDE、把 prompt 放进剪贴板），派过去和派给
                # exec 一样有人接。没有这个开关时，所有 GUI 机器都只能人工 copy
                # prompt —— 这正是 2026-11-06 之前 15 个 agent 全 manual、
                # `dispatch --apply` 恒输出「没有可分派的任务」的原因。
                if mode == "manual" and not a.get("dispatchable"):
                    manual_blocked.append(name)
                    continue
                if mode == "verify" and (c.get("paths") or []):
                    manual_blocked.append(f"{name}(验收模式)")
                    continue
                max_agent = int(a.get("max_concurrency") or 1)
                if planned.get(name, 0) >= max_agent:
                    blocked.append(
                        f"负载已满（{name} {planned.get(name, 0)}/{max_agent}）")
                    continue
                # 两张卡都写了 locks 就按文件级锁精确判（见 conflict.py），
                # 否则仍按 paths 目录前缀判 —— 旧卡行为不变。
                clash = [t for t, bc in occupied
                         if (bc.get("repo") or "") == repo
                         and self._paths_conflict(c.get("paths"), bc.get("paths"),
                                                  c.get("locks"), bc.get("locks"))]
                if len(clash) >= max_per_repo:
                    blocked.append(
                        f"paths/locks 冲突：与在飞的 {clash[0]} 抢同一片文件"
                        f"（{repo} 同组上限 {max_per_repo}）")
                    continue
                cands.append(name)
            if not cands:
                seen: list[str] = []
                # 原因三分（T-0803）：每条都直接回答「这张卡是不是永远派不出去」。
                # T-0821：能力没机器认领、但有技能承担时，直接给出技能 id/版本/指纹，
                # 不然人只能看到「能力缺失」，不知道仓库里其实已经有这个能力包。
                _hint = skill_hint_for(self, list(unknown_needs or []) + list(cap_lacked or []))
                if _hint:
                    seen.append(_hint)
                if unknown_needs:
                    seen.append(
                        f"能力缺失：无机器声明该能力 {', '.join(unknown_needs)}"
                        f"（当前 {len(vocab)} 个词表里都没有；这张卡永远派不出去，"
                        f"要改卡面或补机器声明）")
                elif cap_lacked:
                    detail = "、".join(
                        f"{n} 缺 {','.join(v)}" for n, v in cap_lacked.items())
                    seen.append(f"能力缺失（{detail}）")
                if not repo_registered:
                    seen.append(
                        f"仓不匹配：没有任何 agent 登记仓 {repo or '未填'}"
                        f"（先 `hive agent add --repo {repo or '<仓>'}...`）")
                elif repo_blocked:
                    seen.append(
                        f"仓不匹配（{', '.join(repo_blocked)} 未登记 {repo}）")
                if manual_blocked and len(capable_agents) == len(manual_blocked):
                    seen.append(
                        f"人工优先：有 {len(manual_blocked)} 台能做"
                        f"（{', '.join(manual_blocked)}），但全是 manual/验收模式"
                        f"（等人工接手，不会自动派）")
                for r in blocked:
                    if r not in seen:
                        seen.append(r)
                # 机器硬过滤把所有人都筛掉了：skip 原因必须点名「缺哪个键、卡面
                # 要什么」，否则看板上只会看到「没有空闲且能力匹配的 agent」，
                # 人得从头猜是哪台机器的声明写错了。
                if machine_skip:
                    seen.append("机器条件不满足（" + "；".join(machine_skip) + "）")
                skipped.append((c["id"], "；".join(seen) or "没有空闲且能力匹配的 agent"))
                continue
            cands.sort(key=lambda n: (planned.get(n, 0),
                                      0 if c.get("agent") == n else 1, n))
            name = cands[0]
            if shadow is not None:
                shadow.note(c["id"], list(cands), name, dict(planned))
            max_agent = int(agents[name].get("max_concurrency") or 1)
            reason = (f"能力匹配；仓匹配（{repo}）；"
                      f"负载 {planned.get(name, 0)}/{max_agent}；"
                      f"paths/locks 与在飞的卡不冲突（同组上限 {max_per_repo}）；依赖就绪")
            plan.append((c, name, reason))
            planned[name] = planned.get(name, 0) + 1
            occupied.append((c["id"], c))  # 后续候选要躲开它占的 paths

        if as_json:
            print(json.dumps({
                "plan": [{"task": c["id"], "agent": n, "repo": c.get("repo"),
                          "priority": c.get("priority"), "reason": r}
                         for c, n, r in plan],
                "skipped": [{"task": t, "reason": r} for t, r in skipped]
                           + [{"task": t, "reason": r} for t, r in ttl_cached],
                "max_per_repo": max_per_repo,
                "applied": bool(apply),
                "rep_shadow": shadow.stats() if shadow is not None else {"enabled": False},
            }, ensure_ascii=False, indent=2))
            return

        if plan:
            print(f"{'TASK':<9}{'PRI':<5}{'REPO':<8}{'-> AGENT':<16}"
                  f"{'LOAD':<8}REASON")
            for c, n, r in plan:
                max_agent = int(agents[n].get("max_concurrency") or 1)
                print(f"{c['id']:<9}{c.get('priority', ''):<5}{c.get('repo', ''):<8}"
                      f"{'-> ' + n:<16}{planned.get(n, 0)}/{max_agent:<6}派：{r}")
        else:
            print("没有可分派的任务")
        for tid, reason in skipped:
            print(f"  skip {tid}（不派）: {reason}")
        for tid, reason in ttl_cached:
            print(f"  skip {tid}（不派）: {reason}")

        if apply and plan:
            if claim_backend() == "store":
                for c, n, _r in plan:
                    store_assign(c["id"], n)
                log(f"已分派 {len(plan)} 张卡（store；不写 Git assign）")
                return len(plan)
            for c, n, _r in plan:
                self._assign_local(c["id"], n)
            summary = ", ".join(f"{c['id']}->{n}" for c, n, _r in plan)
            paths: list[str] = []
            for c, n, _r in plan:
                paths += self._card_paths(c["id"], n, project=project_of(c))
            self.commit_and_push(f"dispatch: {summary}", paths)
            log(f"已分派 {len(plan)} 张卡")
        elif plan:
            print("（dry-run；加 --apply 才写入）")
        return len(plan)

    def cmd_prompt(self, tid: str, *, agent: str | None = None,
                   fmt: str = "markdown", clip: bool = False) -> str:
        """渲染一张卡的派发指令（`hive prompt`）。

        `fmt`: "markdown" 打印正文；"json" 打印可被脚本 `json.loads` 的 payload。
        `clip`: 尝试复制到系统剪贴板，失败只警告不改变退出码（剪贴板是增强，不是契约）。
        """
        if dp is None:
            raise HiveError("缺少 dispatch_prompt.py：把它拷到 hive.py 同目录再试")
        self.fetch()
        card = self.card(tid)                    # 卡不存在 → HiveError（退出码 1）
        body = card.pop("_body", "")             # body 来自 parse_card，不再拼 frontmatter
        card.pop("_path", None)
        if fmt == "json":
            text = dp.render_dispatch_prompt(card, agent=agent,
                                             output_format="json", body=body)
        elif fmt == "markdown":
            text = dp.render_dispatch_prompt(card, agent=agent,
                                             output_format="markdown", body=body)
            # 机器硬条件（T-0600）：「机器条件」段放在正文（执行契约）之前，
            # 接卡的 agent 一上手就知道这台机器该不该领。无字段的卡返回 ""，
            # 输出与升级前逐字节一致；json 形态不动（要保持可 json.loads）。
            block = render_machine_block(card)
            if block:
                text = _insert_before(text, block, "执行契约：")
            # 本机产物卡（T-0602）：最顶部先喊一句，别等建完 worktree 才发现
            # 结果物在另一台机器上。无 artifacts_on 的卡返回 ""，输出逐字节不变。
            warn = render_artifact_warning(card)
            if warn:
                text = warn + text
        else:
            raise HiveError(f"不支持的 --format {fmt!r}（可选 markdown/json）")

        if clip:
            _copy_clipboard(text)                # 失败只 log 警告，不抛
        if fmt == "json":
            print(text)                          # stdout 只有一个 JSON 对象
        else:
            # 有人在看板上给这张卡留过话 → 附在派发指令后面，接卡的 agent 一上手就看到
            notes = render_chat_notes(chat_notes_for_task(tid))
            if notes:
                text += notes
            print(text, end="")
        return text

    def cmd_dispatch_mark(self, tid: str, agent: str | None = None,
                          clear: bool = False) -> dict:
        """给任务卡打「已推送给 X」标记（`hive dispatch-mark`）。

        推送（通知 agent 来领）与真正分派（assign，改 state/owner）是两件事：
        这里只写 `dispatched_to` / `dispatched_at`，state 保持 ready ——
        真正把活塞给谁仍由 `assign` 决定。
        """
        if dt is None:
            raise HiveError("缺少 dispatch_tracking.py：把它拷到 hive.py 同目录再试")
        self.fetch()
        card = self.card(tid)
        if clear and agent:
            raise HiveError("--clear 与 --agent 互斥，一次只给一个")
        if clear:
            new_card = dt.clear_dispatched(card)
            who = "清空"
        else:
            if not agent:
                raise HiveError("dispatch-mark 需要 --agent <name>（或加 --clear）")
            self.agent(agent)                     # 校验已登记，尽早报错
            new_card = dt.mark_dispatched(card, agent)
            who = agent
        # 只覆盖这两个字段，其余原样保留；state 不动（仍是 ready）
        card["dispatched_to"] = new_card["dispatched_to"]
        card["dispatched_at"] = new_card["dispatched_at"]
        self.save_card(card)
        self.commit_and_push(f"dispatch-mark {tid} -> {who}",
                             [card_relpath(tid, project_of(card))])
        log(f"{tid} 已标记推送 -> {who}")
        return {"task": tid, "state": card["state"],
                "dispatched_to": card["dispatched_to"],
                "dispatched_at": card["dispatched_at"]}

    # -- 代码仓同步（T-0193） --------------------------------------------- #
    def _sync_one_repo(self, name: str, path: Path,
                       *, allow_remote: bool = True) -> dict:
        """把单个代码仓对齐到 origin 主线，**只快进、绝不强制**。

        与 `_sync_for_commit` 同一套安全边界：网络类 git 操作走 `git_net`（带
        HIVE_NET_TIMEOUT），合并且只 `merge --ff-only`；ff 失败只说明原因并跳过，
        绝不用 `reset --hard` / `--force`。本机未提交改动只要不与传入提交重叠，
        原样保留（git 自己保证）；万一重叠，git 拒绝 ff 且不丢任何东西。

        返回结构化结果 dict：
          status: up-to-date / fast-forwarded / ahead / diverged /
                  unreachable / missing / no-remote

        `ahead` 是「本地领先远端」的终态：远端已无新提交可快进，等 push 把
        本地提交带上去。它必须与 `fast-forwarded` 分开，否则调用方会把
        「什么都没动」当成「刚追上」，对着同一个 sha/target 反复重试。
        """
        path = path.expanduser()
        if not path.exists():
            return {"repo": name, "path": str(path), "status": "missing",
                    "reason": "本机路径不存在"}

        # T-0216：先 ls-remote 比对远端 SHA，没变就不白跑 git fetch --prune。
        # fetch_if_changed 返回 True 的三种情况：HIVE_FETCH_ALWAYS=1、ls-remote
        # 失败（网络抖动回落）、远端 SHA 确实变了。返回 False = 远端没动。
        # T-0353：节流器判定本轮零 Gitea 流量时，连 ls-remote 都不发，只按
        # 本地已有的 origin/* ref 做本地判定 / 快进。
        if allow_remote and fetch_if_changed(path):
            try:
                git_net(["fetch", "--prune", "origin"], path)
            except HiveError as e:
                return {"repo": name, "path": str(path), "status": "unreachable",
                        "reason": str(e).splitlines()[0] if str(e).strip() else "fetch 失败"}

        # 0.16.06 修好的主线解析顺序原样保留：origin/main 优先，其次 master。
        remote_ref = ("origin/main" if rev_parse(path, "origin/main")
                      else "origin/master")
        remote = rev_parse(path, remote_ref) or ""
        head = rev_parse(path, "HEAD")
        if not remote:
            return {"repo": name, "path": str(path), "status": "no-remote",
                    "reason": "origin/main（或 origin/master）不存在"}
        if not head or head == remote:
            return {"repo": name, "path": str(path), "status": "up-to-date"}

        # T-0353：复用 status 的同一个三态判定（hive_repos.assess_sync_state）。
        # 干净分叉 → 连 merge 都不试，直接交人工裁决；脏工作区是**代码仓**，
        # 沿用 T-0193 契约：只试 ff-only，git 自己保护未提交改动（不重叠时
        # 照样快进），绝不 reset --hard / checkout / stash / clean。
        if hive_repos is not None:
            assess = hive_repos.assess_sync_state(path, remote_ref=remote_ref)
            if assess["state"] == hive_repos.CLEAN_DIVERGED:
                return {"repo": name, "path": str(path), "status": "diverged",
                        "reason": "本地与 %s 分叉，需人工裁决；已跳过自动合并"
                                  % remote_ref}

        # 撞锁（被中断的 git 留下 index.lock）时先自愈再重试一次：
        # 代码仓和协调仓一样会被「重启/断电打断在写索引半路」卡死。
        if hive_repos is not None:
            rc, _out, merge_err = hive_repos.git_write(
                path, ["merge", "--ff-only", remote], timeout=120.0)
            p_stderr = merge_err or ""
        else:
            p = git(["merge", "--ff-only", remote], path, check=False)
            rc, p_stderr = p.returncode, (p.stderr or "")
        if rc == 0:
            # rc=0 不等于「刚快进」：本地领先远端时 git 只回
            # "Already up to date."，HEAD 一动不动。旧代码一律记
            # fast-forwarded 并写入本地 HEAD，于是 sha ≠ target，
            # 补偿循环每轮都判「还差一截」再跑一遍 merge —— 永不收敛。
            # 2026-11-24 现场：light 仓同一对 sha/target 刷了 99 次、
            # 每 4~5 分钟一轮，整段时间线上都是 git 进程。
            new_head = rev_parse(path, "HEAD") or head
            if new_head != head:
                return {"repo": name, "path": str(path),
                        "status": "fast-forwarded", "sha": new_head}
            if git_ok(["merge-base", "--is-ancestor", remote, new_head], path):
                behind = (git(["rev-list", "--count",
                               f"{remote}..{new_head}"], path, check=False)
                          .stdout.strip() or "?")
                return {"repo": name, "path": str(path), "status": "ahead",
                        "sha": new_head,
                        "reason": f"本地领先 {remote_ref} {behind} 个提交，"
                                  "等待 push；远端没动就不重试"}
            # HEAD 没动、远端也不是祖先：说明 git 认为已是最新（例如远端
            # 指向的就是 HEAD 的另一条等价路径），按 up-to-date 收口。
            return {"repo": name, "path": str(path), "status": "up-to-date",
                    "sha": new_head}

        # ff 失败：本地分叉，或未提交改动与传入提交重叠。绝不自动解冲突。
        dirty = git(["status", "--porcelain", "--untracked-files=no"], path,
                    check=False).stdout.strip()
        err_lines = (p_stderr or "").strip().splitlines()
        reason = err_lines[0] if err_lines else "无法快进合并"
        out = {"repo": name, "path": str(path), "status": "diverged",
               "reason": reason}
        if dirty:
            out["dirty"] = dirty
        return out

    def cmd_sync_repos(self, repo: str | None = None, as_json: bool = False,
                       quiet: bool = False, prompt: bool = True) -> dict:
        """同步本机登记的代码仓到 origin 主线（只快进）。

        `hive sync-repos`：对 `resolve_repos()` 解析成功的每个本机路径执行
        fetch + merge --ff-only origin（网络操作带 HIVE_NET_TIMEOUT）。
        `--repo <name>` 只同步指定仓；`--json` 输出结构化结果。

        **解析不出唯一路径时不再猜**：不拿别的机器登记的路径凑数，也不在
        多个同名目录里随手挑一个。结果是 needs-confirm / missing，并带候选
        与下一步命令；交互式终端下会直接问用户，选择写进本机记忆。

        quiet=True 时不打印也不问（orchestrate 复用，只返回结构）。
        本命令是只读同步，不做任何卡片写操作。

        T-0353：orchestrate 通过 `self._sync_repos_throttled=True` 标记自己，
        于是复用与 status 同一个 `hive_repos.SyncThrottle`（T2 1800s ±20%
        jitter + T0/T1 提前触发），60s 一个 tick 不再每次都 ls-remote 打
        Gitea。显式 CLI 调用 force 一次对账，旧语义完全不变。
        """
        throttled = bool(getattr(self, "_sync_repos_throttled", False))
        gate = self._sync_gate("sync-repos", force=not throttled)
        decision = gate["decision"]
        if throttled and not decision["due"]:
            # 窗口内：连 resolve_repos / ls-remote 都不做。needs-confirm /
            # missing 的判定根本没被触发，自然不存在「替用户猜路径」。
            return {"results": [], "skipped": decision["reason"]}
        allow_remote = bool(decision["ask_remote"])

        resolved = self.resolve_repos()
        if repo:
            if repo not in resolved:
                raise HiveError(f"没有登记代码仓 {repo}")
            targets = [repo]
        else:
            targets = sorted(resolved)

        # 交互式问路：终端 + 非 JSON + 非 quiet。只在有候选时问，避免为
        # 一台机器上压根没 clone 的仓逐个弹问题。
        if prompt and not as_json and not quiet and hive_repos is not None:
            store = hive_repos.BindingStore(host=current_host())
            changed = False
            for name in targets:
                item = resolved.get(name) or {}
                if item.get("status") not in ("ambiguous", "missing"):
                    continue
                if not item.get("candidates"):
                    continue
                chosen = hive_repos.ask_path(name, item)
                if not chosen:
                    continue
                p = Path(chosen).expanduser()
                if not hive_repos.is_git_repo(p):
                    print(f"[hive] {name}: {p} 不是 git 仓，跳过", file=sys.stderr)
                    continue
                try:
                    store.set(name, p, remote=hive_repos.remote_url(p),
                              source="user")
                except OSError as e:
                    print(f"[hive] {name}: {e}", file=sys.stderr)
                    continue
                print(f"[hive] {name}: 已记住本机路径 {p}（下次不再问）",
                      file=sys.stderr)
                changed = True
            if changed:
                self._repo_resolution = None
                resolved = self.resolve_repos()

        results = []
        for name in targets:
            item = resolved.get(name) or {}
            if item.get("status") == "ok" and item.get("path"):
                one = self._sync_one_repo(name, Path(item["path"]),
                                          allow_remote=allow_remote)
                one["source"] = item.get("source") or ""
                one["verified"] = bool(item.get("verified"))
                one["notes"] = item.get("notes") or []
                results.append(one)
                continue
            if item.get("status") == "ambiguous":
                results.append({
                    "repo": name, "path": "", "status": "needs-confirm",
                    "reason": "本机有多个同名候选，未同步（不猜）",
                    "candidates": item.get("candidates") or [],
                    "notes": item.get("notes") or [],
                })
                continue
            results.append({
                "repo": name, "path": "", "status": "missing",
                "reason": "本机找不到可用路径（不再回退到别的机器的登记）",
                "candidates": item.get("candidates") or [],
                "notes": item.get("notes") or [],
            })

        if not quiet:
            if as_json:
                print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
            else:
                for r in results:
                    status = r["status"]
                    if status in ("up-to-date", "fast-forwarded", "ahead",
                                  "diverged"):
                        if status == "up-to-date":
                            print(f"{r['repo']}: 已最新")
                        elif status == "fast-forwarded":
                            print(f"{r['repo']}: 快进到 {r.get('sha', '')[:12]}")
                        elif status == "ahead":
                            print(f"{r['repo']}: 本地领先远端"
                                  f"（{r.get('reason', '待推送')}）")
                        else:
                            print(f"{r['repo']}: 落后但无法快进（{r.get('reason', '')}）")
                        for n in (r.get("notes") or [])[:3]:
                            print(f"    注意: {n}")
                    elif status == "unreachable":
                        print(f"{r['repo']}: 远端不可达（{r.get('reason', '')}）")
                    elif status == "no-remote":
                        print(f"{r['repo']}: 找不到远端主线（{r.get('reason', '')}）")
                    elif status == "missing":
                        print(f"{r['repo']}: {r.get('reason', '本机路径不存在')}")
                        for c in r.get("candidates") or []:
                            print(f"    候选: {c['path']}")
                        print(f"    提示: hive repo bind {r['repo']} <path>"
                              "（或 hive repo scan 看全量）")
                    elif status == "needs-confirm":
                        print(f"{r['repo']}: 本机有多个候选，未同步（不猜）")
                        for c in r.get("candidates") or []:
                            print(f"    候选: {c['path']}（{c.get('kind')} 匹配）")
                        print(f"    提示: hive repo bind {r['repo']} <path> 指定")
                    else:
                        print(f"{r['repo']}: {status}")
        # 真做完一轮对账才推进窗口（状态落在 git 内部目录，不污染工作区）。
        if gate["available"] and decision["due"]:
            gate["throttle"].commit(decision, reason=decision["reason"])
        out = {"results": results}
        if throttled:
            out["sync_tier"] = decision.get("tier") or "T2"
        return out

    def _doctor_card_tracking(self, warns: list) -> None:
        """卡只落在工作区、没进 git —— 这条缺口以前没有任何检查能发现。

        真实事故（T-0543..T-0546）：出题脚本直接调 `write_card()` 落盘 4 张卡，
        绕过了 `hive task new` 末尾的 `commit_and_push()`。后果是三重叠加的：
          - git 里没有这 4 张卡（新节点 / 新 clone / 别的看板都看不到）；
          - 协调仓工作区长期有未跟踪文件 → `hive status` 判 dirty →
            看板自动同步被永久跳过，还挂着一条「自动同步已跳过」的横幅；
          - store 通道照常能派单（claim 走 SQLite），所以缺口不体现在任何卡面上，
            直到有人对着看板问「这是怎么回事」。
        `git ls-files` 只看索引，不动工作区，符合体检只读的定位。
        """
        proc = git(["ls-files", "--", "tasks"], self.dir, check=False)
        if proc.returncode != 0:
            return                          # 不是 git 仓 / 命令失败：不猜
        tracked = {ln.strip() for ln in (proc.stdout or "").splitlines()
                   if ln.strip()}
        untracked = [p.stem for p in sorted((self.dir / "tasks").glob("T-*.md"))
                     if f"tasks/{p.name}" not in tracked]
        if not untracked:
            return
        shown = ", ".join(untracked[:8]) + (" …" if len(untracked) > 8 else "")
        warns.append(
            f"{len(untracked)} 张卡只在工作区、没进 git：{shown}"
            " —— 别的节点拉不到，checkout/clean 就丢；协调仓也会一直是「脏」的，"
            "看板自动同步被永久跳过。先 git add 这些卡再按 `task: add <tid>` 提交")

    def _doctor_queue_backlog(self, warns: list) -> None:
        """体检：本地待同步结果队列里压着的卡（T-0705）。"""
        queued = queued_store_results(self.dir)
        if not queued:
            return
        names = ", ".join(str(q.get("task") or "?") for q in queued[:6])
        more = " …" if len(queued) > 6 else ""
        bad = [q for q in queued if q.get("_error")]
        warns.append(
            f"本地待同步结果队列有 {len(queued)} 条（{names}{more}）："
            f"这些卡 store 侧还没有结果，看板/claim 视图会当作没交；"
            f"集群恢复后跑 `hive store sync` 补写（幂等）"
            + (f"；其中 {len(bad)} 个队列文件损坏，需人工看 "
               f"{store_queue_dir(self.dir)}" if bad else ""))

    def _doctor_store_consistency(self, cards: dict, errors: list,
                                  warns: list) -> None:
        """store 副本一致性体检：让多机协同的不一致自己喊出来。

        两类问题都曾真实出现过，且都不能靠水位发现：
          1) Git 卡面有、store 没摄入 → claim 报「没有任务」；
          2) 各节点 commit_seq 相同、tasks 数却不同 → follower 的追平条件
             `target > commit_seq` 永不成立，差异永远不会自愈。
        """
        store = local_store()
        if store is None:
            warns.append("claim_backend=store，但本机 store 不可用")
            self._doctor_queue_backlog(warns)
            return
        rows = store.tasks()
        missing = sorted(set(cards) - set(rows))
        if missing:
            shown = ", ".join(missing[:8]) + (" …" if len(missing) > 8 else "")
            warns.append(
                f"本机 store 缺 {len(missing)} 张卡（Git 有、store 没有）：{shown}"
                " —— 这些卡在本机视图里 claim 会报「没有任务」；"
                "重启 hived 或走 store/ingest 补齐")
        local_n, local_seq = len(rows), store.commit_seq()

        # 逐卡对账：终态卡的 store.state 必须与 Git 卡面一致；lease lost
        # 会造成「Git 有归档结果、store.results 缺记录」，两边视图各说各话。
        state_diff: list[str] = []
        result_missing: list[str] = []
        for tid, c in cards.items():
            git_state = str(c.get("state") or "").strip().lower()
            store_state = str((rows.get(tid) or {}).get("state") or "").strip().lower()
            if git_state in ("done", "closed") and store_state != git_state:
                state_diff.append(
                    f"{tid}(卡面{git_state}/store{store_state or '无'})")
            if (git_state == "done"
                    and (self.dir / "results" / f"{tid}.json").exists()
                    and store.result_info(tid) is None):
                result_missing.append(tid)
        if state_diff:
            warns.append(
                f"store 状态与 Git 卡面不一致（{len(state_diff)} 张）："
                f"{', '.join(state_diff[:6])}{' …' if len(state_diff) > 6 else ''}"
                f" —— hive repair --apply 可对齐")
        if result_missing:
            warns.append(
                f"Git 有归档结果但 store.results 缺记录（{len(result_missing)} 张）："
                f"{', '.join(result_missing[:6])}"
                f"{' …' if len(result_missing) > 6 else ''}"
                f" —— Git 侧归档完整，land 读 Git 不受影响；"
                f"多为历史结果已归档或本机 store 尚未从 leader 追平，"
                f"若看板/claim 视图缺结果再核对副本水位；"
                f"本机提交过但没落库的，`hive store sync --task <tid>` 可补写")

        # 结果待同步队列（T-0705）：队列里有东西 = 上次 submit 没写进 store，
        # 不能只活在 .hive/ 里没人知道，这里必须点名并给出补写命令。
        self._doctor_queue_backlog(warns)

        code, data = _cluster_http("GET", "state", timeout=1.0)
        if not isinstance(data, dict):
            return   # 集群没起 / 测试环境：跨节点检查优雅跳过
        state = data.get("state") if isinstance(data.get("state"), dict) else data
        seen: set[str] = set()
        diffs: list[tuple[str, int, int]] = []
        for n in state.get("nodes") or []:
            if not isinstance(n, dict) or n.get("status") != "alive":
                continue
            url = str(n.get("url") or "").rstrip("/")
            if not url or url in seen:
                continue
            seen.add(url)
            s = _node_store_summary(url)
            if not s:
                continue
            peer_n, peer_seq = int(s.get("tasks") or 0), int(s.get("commit_seq") or 0)
            if (peer_n, peer_seq) != (local_n, local_seq):
                diffs.append((str(n.get("name") or url), peer_n, peer_seq))
        if not diffs:
            return
        detail = "、".join(f"{name}={n}张(seq={seq})"
                          for name, n, seq in diffs[:3])
        if all(seq == local_seq for _, _, seq in diffs):
            errors.append(
                f"store 副本内容不一致但水位相同：本机 {local_n} 张(seq={local_seq})；"
                f"{detail} —— 两边 commit_seq 一样，follower 的追平条件"
                " target > commit_seq 永不成立，差异不会自愈；"
                "重启本机 hived，或对缺卡走 store/ingest")
        else:
            warns.append(
                f"store 副本尚未追平：本机 {local_n} 张(seq={local_seq})；"
                f"{detail} —— 等心跳同步，或手动触发追平")

    def cmd_doctor(self) -> bool:
        errors: list[str] = []
        warns: list[str] = []
        env_failed: list[str] = []        # 判据在本机跑不动（环境性假红）
        verdict_mismatch: list[str] = []  # 人工判绿但结果台账仍是 failed
        dead_needs: list[str] = []        # 含未知 needs 词的卡（T-0803）
        if not (self.dir / ".git").exists():
            print("[ERR] 不是 git 仓库")
            return False
        try:
            self.fetch()
        except HiveError as e:
            warns.append(f"fetch 失败（离线？）: {str(e).splitlines()[0]}")
        if not rev_parse(self.dir, "origin/main"):
            errors.append("缺少 origin/main")

        cards: dict[str, dict] = {}
        # T-0603：命名空间体检。非法项目目录 / 同 tid 双目录是最危险的分叉，
        # 必须在读卡前就报出来；Card 的 project 字段与所在目录不一致也要报，
        # 否则两个视图会指向不同分支。
        tasks_root = self.dir / "tasks"
        if tasks_root.is_dir():
            for d in sorted(tasks_root.iterdir()):
                if (d.is_dir() and d.name not in ("archive", DEFAULT_PROJECT)
                        and not PROJECT_SLUG_RE.match(d.name)):
                    errors.append(
                        f"tasks/{d.name}/: 非法项目目录名 —— {PROJECT_RULE}")
        seen_paths: dict[str, str] = {}
        for p in iter_card_files(self.dir):
            d = project_of_dir(p, self.dir)
            rel = p.relative_to(self.dir).as_posix()
            try:
                data, _body = parse_card(p)
            except HiveError as e:
                errors.append(str(e))
                continue
            tid = data.get("id")
            if tid != p.stem:
                errors.append(f"{p.name}: id={tid!r} 与文件名不一致")
            for k in ("title", "repo", "state"):
                if not data.get(k):
                    errors.append(f"{p.name}: 缺字段 {k}")
            card_proj = str(data.get("project") or "").strip()
            if card_proj and not PROJECT_SLUG_RE.match(card_proj):
                errors.append(f"{rel}: 非法 project 字段 {card_proj!r} —— {PROJECT_RULE}")
            elif card_proj and card_proj != d:
                errors.append(
                    f"{rel}: project={card_proj!r} 与所在目录 {d!r} 不一致")
            if tid in seen_paths and seen_paths[tid] != d:
                errors.append(
                    f"任务 {tid} 同时存在于默认目录与项目目录（{seen_paths[tid]} / {d}）："
                    f"{seen_paths[tid]} → {card_relpath(tid, seen_paths[tid])}，"
                    f"{d} → {card_relpath(tid, d)}；这是最危险的分叉，必须删掉其中一份")
            seen_paths[tid] = d
            if tid in cards:
                errors.append(f"重复 id {tid}")
            data["project"] = d
            data["_path"] = p
            data["_body"] = _body
            cards[tid] = data

            # 机器硬条件（T-0600）：非法键 / 缺值不许静默忽略 —— 静默的后果是
            # 「卡上一行条件从来没生效」，而现场表现是「跑到一半说没有相关文件」。
            raw_m = data.get("machine_requirements")
            if raw_m:
                dup_warns: list[str] = []
                try:
                    if hive_machine is not None:
                        hive_machine.parse_requirements(
                            raw_m, on_warning=dup_warns.append)
                except ValueError as exc:   # MachineError 是 ValueError 的子类
                    errors.append(
                        f"{p.stem}: machine_requirements 非法 —— {exc}；"
                        f"原文 {_machine_raw_text(raw_m)}")
                for m in dup_warns:
                    warns.append(f"{p.stem}: {m}")

        agents = self.agents()
        if not agents:
            warns.append("还没有登记 agent")
        for name, a in agents.items():
            mode = a.get("mode") or ("manual" if a.get("manual") else "exec")
            if mode not in AGENT_MODES:
                errors.append(f"agent {name}: mode={mode!r} 非法")
            if mode == "exec" and not a.get("command"):
                errors.append(f"agent {name}: exec 模式没有 command")
            # accept 不需要 command：接单方是定时任务唤起的 AI，不是常驻 worker。
            # 没写 accept_window_minutes 就走默认值，不算错。
            if not a.get("repos"):
                warns.append(f"agent {name}: 没有配置 repos")
            for repo, path in (a.get("repos") or {}).items():
                if not Path(path).expanduser().exists():
                    warns.append(f"agent {name}: 本机看不到 {repo}={path}（可能不在本机）")

        claim_refs = git(["for-each-ref", "--format=%(refname)",
                          "refs/remotes/origin/claim/"], self.dir).stdout.split()
        running_claims = 0
        for ref in claim_refs:
            tid = ref.rsplit("/", 1)[-1]
            info = read_ref_file(self.dir, ref, f"claims/{tid}.json")
            if tid not in cards:
                warns.append(f"租约 {tid} 没有对应任务卡")
            if not isinstance(info, dict) or not info.get("agent"):
                errors.append(f"租约 {ref} 内容不合法")
                continue
            has_res = self.result_info(tid)
            if not has_res:
                running_claims += 1
            lease = info.get("lease_until")
            if lease and not has_res:
                try:
                    if parse_iso(lease) < now():
                        warns.append(f"任务 {tid} 租约已过期（{info.get('agent')}）")
                except ValueError:
                    errors.append(f"租约 {tid} 的 lease_until 无法解析")

        res_refs = git(["for-each-ref", "--format=%(refname)",
                        "refs/remotes/origin/res/"], self.dir).stdout.split()
        merge_ready = 0
        stale_res: list[str] = []
        for ref in res_refs:
            tid = ref.rsplit("/", 1)[-1]
            data = read_ref_file(self.dir, ref, f"results/{tid}.json")
            if tid not in cards:
                warns.append(f"结果 {tid} 没有对应任务卡")
            if not isinstance(data, dict):
                errors.append(f"结果 {ref} 不是合法 JSON")
                continue
            if data.get("status") not in ("done", "failed"):
                errors.append(f"结果 {tid} status={data.get('status')!r} 非法")
            if data.get("status") == "done" and any(v.get("code") for v in data.get("verify") or []):
                errors.append(f"结果 {tid} 标了 done 但 verify 有非零退出码")
            card = cards.get(tid)
            if card is not None and self.result_fenced(card, data):
                warns.append(
                    f"结果 {tid} 由过期租约写入（fence {data.get('fence')} < "
                    f"卡面 {self._fence_of(card)}），land 会拒绝；请 retry")
            # 「待合入」的正确口径 = 结果 done 且卡面还没关。旧版直接拿
            # res 分支总数当待合入，failed 结果、close 后没删干净的残留
            # 分支全算进来，数字虚高（今天实测 7 个里只有 1 个是真的）。
            if (data.get("status") == "done" and card is not None
                    and card.get("state") not in ("done", "closed")):
                merge_ready += 1
            if card is not None and card.get("state") in ("done", "closed"):
                stale_res.append(tid)
                warns.append(
                    f"{tid}: 卡已 {card.get('state')} 但 res/{tid} 分支还在"
                    f"（残留分支；hive repair --apply 可清理）")

        inbox = self.dir / "inbox"
        if inbox.is_dir():
            for d in sorted(inbox.iterdir()):
                if d.is_dir() and d.name not in agents:
                    warns.append(f"inbox/{d.name} 没有对应的 agent 登记")

        for p in sorted((self.dir / "results").glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                errors.append(f"归档结果 {p.name} 不是合法 JSON")
                continue
            if p.stem not in cards:
                warns.append(f"归档结果 {p.stem} 没有对应任务卡")
            if data.get("status") not in ("done", "failed"):
                errors.append(f"归档结果 {p.name} status={data.get('status')!r} 非法")

        for tid, c in cards.items():
            st = c.get("state")
            if st in ERROR_STATES:
                errors.append(f"{tid}: 状态 {st} —— 合并冲突，必须尽快解决")
            elif st == "needs_review":
                warns.append(f"{tid}: 状态 needs_review，等人确认")
            elif st == "blocked":
                # 「重试额度烧光」和「等外部资源」是两回事，得分开点名：
                # 前者说明这张卡反复失败、自动重派已停，需要人来决断。
                if self._retries_left(c) <= 0 and int(c.get("retries") or 0) > 0:
                    warns.append(
                        f"{tid}: blocked —— 重试额度烧光（retries="
                        f"{c.get('retries')} / max={self._max_retries(c)}），"
                        f"自动重派已停，需人工决断（hive retry 或改 max_retries）")
                else:
                    warns.append(f"{tid}: blocked（等资源/等外部条件）")
            # 看门狗视角：in-flight 卡的死活（与 hive watchdog 同源判定）
            if st in IN_FLIGHT_STATES:
                b = task_budget(c, str(c.get("_body") or ""))
                cur_t = int(c.get("timeout_minutes") or 0)
                cur_l = int(c.get("lease_minutes") or 0)
                if cur_t < b["timeout_minutes"] or cur_l < b["lease_minutes"]:
                    warns.append(
                        f"{tid}: 时间预算偏紧 timeout={cur_t}m / lease={cur_l}m，"
                        f"复杂度建议 {b['timeout_minutes']}m / {b['lease_minutes']}m"
                        f"（{b['note']}）；`hive task retime --apply` 可批量调大")
                if self.result_info(tid) is not None:
                    warns.append(f"{tid}: 有结果却还停在 {st}（land_lag，该去 land 了）")
                else:
                    dclaim = self.claim_info(tid)
                    if dclaim is None:
                        if st == "running":
                            warns.append(f"{tid}: running 但没有 claim（孤儿，watchdog 可回收）")
                        else:
                            warns.append(f"{tid}: assigned 但没有 claim"
                                         f"（worker 可能还没来领，或已死）")
                    elif (dclaim.get("agent") or "") not in agents:
                        warns.append(f"{tid}: claim 的 agent {dclaim.get('agent')} 未登记（僵尸）")
            if st == "done" and not self.result_info(tid):
                warns.append(f"任务 {tid} 已关闭但没有结果记录")
            res_d = self.result_info(tid)
            # 结果 head 在代码仓不可达 / 代码分支根本没推上来，以前 doctor
            # 一声不吭，只有人真的去跑 land 才发现 blocked。
            if (st not in ("done", "closed") and res_d
                    and res_d.get("status") == "done"):
                try:
                    ready, block, _kind = self._land_probe(tid, c, res_d, cards)
                    if not ready:
                        warns.append(f"{tid}: 结果 done 但不能合入 —— {block}")
                except Exception as exc:  # noqa: BLE001 —— 体检不能被单卡拖崩
                    warns.append(f"{tid}: 可合入性探测失败（忽略）：{exc}")
            if res_d and res_d.get("verify"):
                v = _verify_verdict(res_d["verify"])
                if v["verdict"] == "weak-pass":
                    warns.append(
                        f"任务 {tid} 只有弱验收（grep/test -f 之类），"
                        f"成果没被真正执行验证")
            if result_failure_kind(res_d):
                env_failed.append(tid)
            if st == "done" and (res_d or {}).get("status") == "failed":
                verdict_mismatch.append(tid)
            if st == "ready" and c.get("owner"):
                warns.append(f"任务 {tid} 是 ready 但有 owner")
            for n in c.get("needs") or []:
                if not any(n in (set(a.get("abilities") or []) |
                                 set(a.get("capabilities") or []))
                           for a in agents.values()):
                    dead_needs.append(f"{tid}:{n}")

        # 只活在本地工作区的卡：先于 store 体检看，因为它连「卡面」都还没进账。
        self._doctor_card_tracking(warns)

        # 多机协同的核心不变式：store 副本要能随时被体检，而不是等
        # 某个 agent 领卡失败、报出误导文案之后才被人发现。
        if claim_backend() == "store":
            self._doctor_store_consistency(cards, errors, warns)

        # T-0803：未知 needs 词是「这张卡永远派不出去」的硬账。含历史 done 卡，
        # 只报不改；出题人照清单补词/改卡面，别等 dispatch 再说「能力缺失」。
        if dead_needs:
            warns.append(
                f"{len(dead_needs)} 张卡含未知 needs 词（永久派不出去，只报不改）："
                + ", ".join(dead_needs[:20])
                + ("…" if len(dead_needs) > 20 else ""))

        # 近几天反复出现的两类「看着像坏、其实说不清」的账，单独汇总一次，
        # 别让人翻 300 张卡才找到 T-0342 / T-0344 这种环境假红。
        if env_failed:
            sample = ", ".join(env_failed[:5])
            warns.append(
                f"{len(env_failed)} 张卡疑似环境性假红（{sample}"
                f"{'…' if len(env_failed) > 5 else ''}）：verify 在交付机不可执行"
                "（缺依赖 / 平台专有模块 / pytest 收集为空），结果仍按 failed 归档；"
                "请到目标机复跑或人工裁决，不要直接改弱判据")
        if verdict_mismatch:
            sample = ", ".join(verdict_mismatch[:5])
            warns.append(
                f"{len(verdict_mismatch)} 张卡人工判绿但结果台账仍是 failed"
                f"（{sample}{'…' if len(verdict_mismatch) > 5 else ''}）："
                "台账原文保留不订正，看板已标注，属人工裁决不是漏关")

        for w in warns:
            print(f"[WARN] {w}")
        for e in errors:
            print(f"[ERR ] {e}")
        if errors:
            print(f"[FAIL] {len(errors)} 个错误，{len(warns)} 个警告")
            self._doctor_fde_summary(cards)
            self._doctor_workspace_summary()
            return False
        print(f"[ OK ] {len(cards)} 张任务，{len(agents)} 个 agent，"
              f"{running_claims} 个进行中租约，{merge_ready} 个待合入结果"
              + (f"（另有 {len(stale_res)} 个残留 res 分支）" if stale_res else ""))
        self._doctor_fde_summary(cards)
        self._doctor_workspace_summary()
        return True

    def _doctor_workspace_summary(self) -> None:
        """T-1609：doctor 末尾追加 [Workspace] 摘要，失败降级不影响原退出判定。"""
        try:
            if hive_workspace is None:
                print("[Workspace] 跳过：hive_workspace.py 不可用")
                return
            st = hive_workspace.detect(self.dir)
            print(hive_workspace.summary_line(st))
        except Exception:
            print("[Workspace] 跳过：工作区体检不可用")

    def _doctor_fde_summary(self, cards: dict) -> None:
        """T-1392：doctor 末尾追加只读 FDE 巡检摘要，任何失败都降级不影响原判定。"""
        try:
            fde_cards: list[dict] = []
            blocked = 0
            if hive_fde is not None:
                fde_cards = [c for c in cards.values()
                             if hive_fde.is_fde_card(c)]
                blocked = sum(1 for c in fde_cards
                              if hive_fde.fde_block_reason(c))
            script = self.dir / "scripts" / "fde_check.py"
            if not script.is_file():
                print("[FDE] 跳过：fde_check 不可用")
                return
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "hive_fde_check_for_doctor", str(script))
            if spec is None or spec.loader is None:
                print("[FDE] 跳过：fde_check 不可用")
                return
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            result = mod.check_hive(self.dir)
            errs = int(result.get("errors") or 0)
            warns_n = int(result.get("warnings") or 0)
            print(f"[FDE] FDE 卡 {len(fde_cards)} 张 · 被阻塞 {blocked} 张 · "
                  f"巡检 ERROR {errs} / WARN {warns_n}")
            if errs:
                err_issues = [i for i in (result.get("issues") or [])
                              if i.get("level") == "ERROR"][:5]
                for issue in err_issues:
                    msg = str(issue.get("message") or "")
                    if len(msg) > 120:
                        msg = msg[:117] + "..."
                    print(f"[FDE] {issue.get('code', '')}: {msg}")
            elif warns_n == 0:
                print("[FDE] 巡检全部通过")
        except Exception:
            print("[FDE] 跳过：fde_check 不可用")

    def cmd_repair(self, apply: bool = False) -> None:
        """修 doctor 检出的两类状态分叉（默认 dry-run，`--apply` 才动手）。

        只做安全、可重放、不碰内容的动作：
          1) 终态卡还留着 `res/<tid>` 分支 → 删分支（审计记录已在
             `main:results/<tid>.json`，分支只是历史残留，还让「待合入」数虚高）；
          2) 终态卡的 store.state 与 Git 卡面不一致 → 走 `store/close` 对齐，
             经过 oplog 让其它节点能追平，不直接改本机 SQLite。
        刻意不动：卡面本身、代码仓 main、结果 JSON 内容、store.results 记录
        （结果缺记录由 lease lost 造成，Git 侧归档完整，land 读 Git 不受影响）。
        """
        self.fetch()
        cards = self.cards()
        res_refs = git(["for-each-ref", "--format=%(refname:short)",
                        "refs/remotes/origin/res/"], self.dir).stdout.split()
        stale: list[str] = []
        for ref in res_refs:
            tid = ref.rsplit("/", 1)[-1]
            c = cards.get(tid)
            if c and c.get("state") in ("done", "closed"):
                stale.append(tid)

        state_fix: list[tuple[str, bool]] = []
        if claim_backend() == "store":
            _store = local_store()
            srows = _store.tasks() if _store is not None else {}
            for tid, c in cards.items():
                git_state = str(c.get("state") or "").strip().lower()
                sstate = str((srows.get(tid) or {}).get("state") or "").strip().lower()
                if git_state in ("done", "closed") and sstate != git_state:
                    state_fix.append((tid, git_state == "done"))

        print(f"repair 检出：残留 res 分支 {len(stale)} 个，"
              f"store 状态不一致 {len(state_fix)} 张")
        for tid in stale:
            print(f"  res/{tid}: 卡已关闭，分支应删除")
        for tid, done in state_fix:
            print(f"  store {tid}: 应对齐为 {'done' if done else 'closed'}")
        if not apply:
            print("（dry-run，未改动任何东西；加 --apply 生效）")
            return
        for tid in stale:
            ref = branch_ref("res", tid, self._project_for(tid))
            try:
                git_net(["push", "origin", f":refs/heads/{ref}"], self.dir,
                        check=False)
                log(f"repair: 已删除残留分支 {ref}")
            except HiveError as e:
                print(f"[WARN] repair: 删 {ref} 失败：{e}")
        for tid, done in state_fix:
            if store_close(tid, done=done, note="repair: 对齐 Git 卡面") is None:
                print(f"[WARN] repair: store 对齐 {tid} 失败（集群不可达？）")
            else:
                log(f"repair: store {tid} 已对齐为 "
                    f"{'done' if done else 'closed'}")

    # -- 集群升级 ---------------------------------------------------------- #
    def _upgrade_info(self) -> dict:
        """本地版本 vs 主控发布版本。`check` / `status` / `apply` 共用。"""
        self.fetch()
        local_v = version_from_file(self.dir / "hive.py") or VERSION
        rel = release_info(self.dir) or {}
        head = rev_parse(self.dir, "HEAD") or ""
        origin = rev_parse(self.dir, "origin/main") or ""
        behind = bool(
            head and origin and head != origin
            and git(["merge-base", "--is-ancestor", "origin/main", "HEAD"],
                    self.dir, check=False).returncode != 0)
        remote_v = str(rel.get("version") or "")
        newer = False
        if remote_v:
            try:
                cmp = compare_versions(remote_v, local_v)
                # 版本更高，或版本相同但本地落后（同版本的热修复）
                newer = cmp > 0 or (cmp == 0 and behind)
            except HiveError:
                newer = behind
        return {
            "local_version": local_v,
            "remote_version": remote_v,
            "remote_commit": str(rel.get("commit") or ""),
            "published_at": str(rel.get("published_at") or ""),
            "published_by": str(rel.get("published_by") or ""),
            "notes": str(rel.get("notes") or ""),
            "policy": upgrade_policy(),
            "head": head, "origin_main": origin,
            "behind": behind,
            "update_available": bool(remote_v) and newer,
        }

    def _print_upgrade(self, info: dict, as_json: bool = False,
                       verbose: bool = True) -> None:
        if as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return
        print(f"本地版本: {info['local_version']}"
              + (f"  (HEAD {info['head'][:8]})" if info["head"] else ""))
        if not info["remote_version"]:
            print("主控版本: 未发布（协调仓没有 release.json）")
        else:
            print(f"主控版本: {info['remote_version']}"
                  f"  ({info['published_at']} by {info['published_by']})")
            if info["notes"]:
                print(f"变更说明: {info['notes']}")
        print(f"升级策略: {info['policy']}")
        if info["update_available"]:
            print(f"可升级: {info['local_version']} → {info['remote_version']}；"
                  f"跑 `hive upgrade apply`"
                  + ("（manual 策略需加 --yes）" if info["policy"] == "manual" else ""))
        elif info["remote_version"]:
            print("已是最新版本")
        if verbose and info["behind"]:
            print(f"提示: 本地 HEAD 落后 origin/main（{info['head'][:8]} → "
                  f"{info['origin_main'][:8]}）")

    def _upgrade_publish(self, notes: str = "", as_json: bool = False) -> int:
        """主控发布：把当前代码版本写进协调仓 release.json 并广播。"""
        self.fetch()
        head = rev_parse(self.dir, "HEAD") or ""
        origin = rev_parse(self.dir, "origin/main") or ""
        if not head:
            raise HiveError("协调仓还没有任何提交")
        if head != origin:
            raise HiveError(
                f"本地 HEAD {head[:8]} 与 origin/main "
                f"{origin[:8] or '无'} 不一致：先把代码推到 origin 再发布"
                f"（发布的是 origin/main 上那份代码）")
        ver = version_from_file(self.dir / "hive.py")
        parse_version(ver)   # 格式不合法直接抛
        payload = {
            "version": ver,
            "commit": head,
            "published_at": iso(),
            "published_by": (os.environ.get("HIVE_AGENT")
                             or os.environ.get("COMPUTERNAME")
                             or os.environ.get("HOSTNAME") or "controller"),
            "notes": notes or "",
        }
        (self.dir / RELEASE_FILE).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        self.commit_and_push(f"release: v{ver}", [RELEASE_FILE])
        published = cluster_publish_event(
            "upgrade.published", data={"version": ver, "commit": head})
        if as_json:
            print(json.dumps({**payload, "cluster_notified": published},
                             ensure_ascii=False, indent=2))
            return 0
        print(f"已发布 v{ver}（{head[:8]}）到协调仓 main")
        print("集群通知: " + ("已广播" if published
                              else "集群不可用，子节点下次 fetch 也能看到"))
        return 0

    def _request_local_restart(self) -> bool:
        """本机 hived 升级后安排自重启；本机没跑 hived 时什么都不做。

        主控自己那一行在 rollout 里走「本地快进」，不经过
        `handle_upgrade_trigger`，所以重启得在这里补。本机进程知道自己的 pid
        与托管方式，让它自己安排最稳（helper 会先清 stopped 标记、再 SIGTERM、
        最后看有没有托管方接管）—— 这里只负责把「请重启」这一句传给它。

        返回是否真的安排了重启。本机没有 hived 在跑时返回 False（这不算失败：
        在笔记本上手工跑一次 `upgrade rollout --restart` 不该报错）。
        """
        health = _cluster_http("GET", "health", timeout=3.0)
        code, resp = health
        if code != 200 or not isinstance(resp, dict):
            return False
        node = (resp.get("node") or {})
        my_id = str(node.get("id") or "")
        if not my_id:
            return False
        code, resp = _cluster_http(
            "POST", "upgrade",
            {"requester": my_id, "restart": True, "yes": True,
             "skip_apply": True},
            timeout=10.0)
        return code == 200 and isinstance(resp, dict) and \
            bool(resp.get("restart_scheduled"))

    def _upgrade_apply(self, info: dict, yes: bool = False,
                       as_json: bool = False, dry_run: bool = False) -> int:
        """子节点升级：只做 ff-only 快进；脏工作区 / 非快进一律拒绝。"""
        if not info["remote_version"]:
            raise HiveError("主控还没有发布升级（协调仓没有 release.json）")
        if not info["update_available"]:
            print(f"已是最新版本 {info['local_version']}，无需升级")
            return 0
        policy = info["policy"]
        if policy == "never":
            raise HiveError(
                "本机升级策略为 never，拒绝升级；改 "
                "~/.hive/cluster/config.json 的 upgrade_policy，"
                "或设 HIVE_UPGRADE_POLICY=follow")
        if policy == "manual" and not yes:
            raise HiveError(
                f"可升级 {info['local_version']} → {info['remote_version']}，"
                f"但本机策略是 manual；确认后加 --yes")
        dirty = git(["status", "--porcelain", "--untracked-files=no"],
                    self.dir, check=False).stdout.strip()
        if dirty:
            raise HiveError(
                "协调仓有未提交改动，拒绝升级（避免覆盖）："
                + dirty.replace("\n", " ")[:200])
        if dry_run:
            print(f"预演：协调仓将快进到 origin/main "
                  f"{info['origin_main'][:8]}，"
                  f"{info['local_version']} → {info['remote_version']}")
            return 0
        from_head = rev_parse(self.dir, "HEAD") or ""
        git(["merge", "--ff-only", "origin/main"], self.dir)
        to_head = rev_parse(self.dir, "HEAD") or ""
        new_v = version_from_file(self.dir / "hive.py") or info["remote_version"]
        state_dir = upgrade_state_dir()
        state_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "from_version": info["local_version"], "to_version": new_v,
            "from_commit": from_head, "to_commit": to_head,
            "at": iso(), "policy": policy,
        }
        (state_dir / "last.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        if as_json:
            print(json.dumps({**info, "upgraded": True, "to_version": new_v,
                              "to_commit": to_head,
                              "rollback": str(state_dir / "last.json")},
                             ensure_ascii=False, indent=2))
            return 0
        print(f"已升级 {info['local_version']} → {new_v}（{to_head[:8]}）")
        print("提示：hived / 看板进程仍跑着旧代码，重启后生效。")
        print(f"回滚点: {state_dir / 'last.json'}"
              f"（git reset --hard {from_head[:8]} 可回退）")
        return 0

    def _upgrade_rollout(self, info: dict, as_json: bool = False,
                         nodes: list[str] | None = None,
                         yes: bool = False, dry_run: bool = False,
                         restart: bool = False) -> int:
        """主控一键节点升级：把「快进到 origin/main」下发到集群里每台机器。

        为什么由主控统一发起，而不是各节点自己轮询：子节点上的 `hived` 跑着
        的进程不会自己重启，光有 `upgrade check` 永远只是「发现新版本」。
        主控最清楚「谁落后了」，由它对着节点表逐个下发，人只需要点一次。

        下发的是 `/api/cluster/upgrade`，落地端就是子节点的
        `Cluster.handle_upgrade_trigger`，最终调用与 `hive upgrade apply`
        完全相同的实现 —— 闸门（脏工作区 / 非快进 / policy）一个都不少，
        主控只是按了那个按钮，不是绕过它。
        """
        remote_v = str(info.get("remote_version") or "")
        if not remote_v:
            raise HiveError("主控还没有发布升级（协调仓没有 release.json）；"
                            "先 `hive upgrade publish`")
        state = cluster_state() or {}
        me = (state.get("self") or {}).get("id") or ""
        my_node = state.get("node") or me
        rows = []
        # 只下发「这台机器确实落后」的节点：版本一致的不打扰（也避免把
        # 正在跑任务的机器无谓地快进一次）。
        for n in state.get("nodes") or []:
            nid = str(n.get("id") or "")
            if not nid:
                continue
            if nodes and not (nid in nodes or str(n.get("name")) in nodes):
                continue
            if str(n.get("status")) not in ("alive", "suspect"):
                rows.append({"node": n.get("name") or nid, "id": nid,
                             "skipped": True, "reason": "离线"})
                continue
            ver = str(n.get("version") or "")
            try:
                behind = bool(ver) and compare_versions(remote_v, ver) > 0
            except HiveError:
                behind = True          # 版本号不认识（老节点写死 1.0 之类）
            if nid in (me, my_node):
                # 本机（主控）：按 id 判定，不能按名字。
                #
                # 这里只处理「本地版本比发布版本旧/相同」的情况：
                #   * 相同 → 已经是最新，跳过（别跑一次只会回「已是最新」的
                #     apply，也别在预演里打 `fb98 0.16.03 → 0.16.03`）；
                #   * 本地更新 → 属于「发布信息过期」，由上面的 skew 闸门
                #     统一拦截，这里不参与。
                # 早期版本无条件置 behind=True，导致主控永远出现在待升级
                # 列表里（出现假降级行 / 无意义 apply）。
                try:
                    local_cmp = compare_versions(ver, remote_v) if ver else 0
                except HiveError:
                    local_cmp = 0
                behind = local_cmp < 0
            if not behind:
                rows.append({"node": n.get("name") or nid, "id": nid,
                             "skipped": True, "reason": f"已是 {ver or '?'}"})
                continue
            rows.append({"node": n.get("name") or nid, "id": nid,
                         "url": n.get("url") or "", "from": ver})

        # 发布信息与本地代码不一致时，**先别下发**：这说明主控自己还没
        # publish，集群里其它机器的 release.json 也还指着旧版本。此时强行
        # rollout 只会让所有节点「升级到一个比主控还旧的版本」，而且面板上
        # 顶栏写 0.16.03、按钮写 0.16.02，没人能判断哪个是真的。
        local_v = str(info.get("local_version") or "")
        try:
            skewed = bool(local_v and remote_v
                          and compare_versions(local_v, remote_v) != 0)
        except HiveError:
            skewed = False
        if skewed:
            msg = (f"本地版本 {local_v} 与已发布版本 {remote_v} 不一致："
                   f"代码改了但没发布。先跑 `hive upgrade publish` "
                   f"把 {local_v} 发布出去，再执行一键节点升级。")
            if as_json:
                print(json.dumps({"target": remote_v, "skew": True,
                                  "local_version": local_v, "results": [],
                                  "error": msg}, ensure_ascii=False, indent=2))
                return 1
            print(f"发布信息已过期：本地 {local_v}，已发布 {remote_v}")
            print(msg, file=sys.stderr)
            return 1

        results = []
        for row in rows:
            if row.get("skipped"):
                results.append(dict(row, ok=True, skipped=True))
                continue
            if dry_run:
                results.append(dict(row, ok=True, dry_run=True))
                continue
            if row["id"] in (me, my_node):
                # 主控自己：直接本地快进，不用绕一圈 HTTP。
                try:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = self.cmd_upgrade("apply", yes=yes, as_json=True)
                    restarted = False
                    if rc == 0 and restart:
                        # 远端那条分支会由对端的 handle_upgrade_trigger 安排
                        # 重启；本地分支不补这一段，主控自己就永远不会重启 ——
                        # 加了 --restart 却只有子节点生效，最难查。
                        # 只有本机确实跑着 hived 才安排（CLI 单独跑一次
                        # upgrade 的时候不该去杀一个不存在的守护进程）。
                        restarted = self._request_local_restart()
                    results.append(dict(row, ok=rc == 0, code=rc,
                                        restart_scheduled=restarted,
                                        detail=buf.getvalue().strip()[-1500:]))
                except HiveError as exc:
                    results.append(dict(row, ok=False, error=str(exc)))
                continue
            url = str(row.get("url") or "").rstrip("/")
            if not url:
                results.append(dict(row, ok=False, error="节点没上报地址"))
                continue
            code, resp = _cluster_http(
                "POST", "upgrade",
                {"requester": my_node or me, "version": remote_v,
                 "yes": True, "restart": bool(restart)}, 
                timeout=UPGRADE_ROLLOUT_TIMEOUT, url=url)
            resp = resp if isinstance(resp, dict) else {}
            err = str(resp.get("error") or "")
            # 「未知资源 /api/cluster/upgrade」= 对端 hived 还是**没有这个端点
            # 的老进程**。这是工具自身的启动顺序问题（新端点只存在于磁盘代码，
            # 常驻进程要重启才加载），不是配置错。首次上线必然遇到一次，所以
            # 给一条能照做的指引，而不是让运维去猜 404 是什么意思。
            if code == 404 and "upgrade" in err:
                err = ("该节点的 hived 仍是旧进程（没有 /api/cluster/upgrade 端点）。"
                       "先在这台机器上手工 `hive cluster restart` 加载新代码，"
                       "之后的一键升级才能覆盖它")
            results.append(dict(row, ok=code == 200 and bool(resp.get("ok")),
                                code=code, error=err,
                                detail=str(resp.get("detail") or "")[-1500:]))

        if as_json:
            print(json.dumps({"target": remote_v, "results": results},
                             ensure_ascii=False, indent=2))
            return 0 if all(r.get("ok") for r in results) else 1
        print(f"一键节点升级 → v{remote_v}")
        for r in results:
            tag = ("跳过" if r.get("skipped") else ("预演" if r.get("dry_run")
                                                   else ("✓" if r.get("ok") else "✗")))
            line = f"  {tag} {r.get('node')}"
            if r.get("reason"):
                line += f"（{r['reason']}）"
            if r.get("from"):
                line += f"  {r['from']} → {remote_v}"
            if r.get("error"):
                line += f"  错误: {r['error']}"
            print(line)
        bad = [r for r in results if not r.get("ok") and not r.get("skipped")]
        if bad:
            print(f"\n{len(bad)} 台升级失败；其余已快进。"
                  f"升级只换代码，节点重启 hived 后才生效。", file=sys.stderr)
            return 1
        if restart:
            print("\n全部处理完成。已安排各节点自动重启 hived，重启后新版本才生效。")
        else:
            print("\n全部处理完成。升级只换代码，节点重启 hived 后才生效"
                  "（下次加 --restart 可让它们自己重启）。")
        return 0

    def cmd_upgrade(self, action: str = "status", yes: bool = False,
                    notes: str = "", as_json: bool = False,
                    dry_run: bool = False,
                    nodes: list[str] | None = None,
                    restart: bool = False) -> int:
        """集群升级：publish / check / apply / status / rollout（主控一键下发）。"""
        if action == "publish":
            return self._upgrade_publish(notes=notes, as_json=as_json)
        info = self._upgrade_info()
        if action in ("status", "check"):
            self._print_upgrade(info, as_json=as_json, verbose=(action == "check"))
            return 0
        if action == "apply":
            return self._upgrade_apply(info, yes=yes, as_json=as_json,
                                       dry_run=dry_run)
        if action == "rollout":
            return self._upgrade_rollout(info, as_json=as_json, nodes=nodes,
                                         yes=yes, dry_run=dry_run,
                                         restart=restart)
        raise HiveError(
            f"未知的 upgrade 动作 {action!r}"
            f"（status / check / apply / publish / rollout）")

    def retime_budgets(self, apply: bool = False) -> list[dict]:
        """把未关闭卡的时间预算调到复杂度建议值（只调大，不调小）。

        出题时一刀切给 60 分钟，复杂卡跑到一半就被判异常。这里按当前卡面
        重算一遍，已有更宽裕的显式设置保持不动，免得把人调过的值改回去。
        """
        self.fetch()
        out: list[dict] = []
        for tid, c in sorted(self.cards().items()):
            if c.get("state") in ("done", "closed", "shelved"):
                continue
            body = str(c.get("_body") or "")
            b = task_budget(c, body)
            cur_t = int(c.get("timeout_minutes") or 0)
            cur_l = int(c.get("lease_minutes") or 0)
            new_t = max(cur_t, b["timeout_minutes"])
            new_l = max(cur_l, b["lease_minutes"])
            if new_t == cur_t and new_l == cur_l:
                continue
            out.append({
                "id": tid, "state": c.get("state"),
                "old_timeout": cur_t, "timeout": new_t,
                "old_lease": cur_l, "lease": new_l, "note": b["note"],
                "project": project_of(c),
            })
            if apply:
                c["timeout_minutes"] = new_t
                c["lease_minutes"] = new_l
                self.save_card(c, body)
        if apply and out:
            self.commit_and_push(
                f"retime: 按复杂度调大 {len(out)} 张卡的时间预算",
                [card_relpath(r["id"], r.get("project", DEFAULT_PROJECT))
                 for r in out])
        return out

    def cmd_stats(self, as_json: bool = False, days: int = 0) -> None:
        self.fetch()
        cards = self.cards()
        nowdt = now()
        rows = []
        for tid, c in cards.items():
            claim = self.claim_info(tid) or {}
            res = self.result_info(tid) or {}
            finished = res.get("finished_at") or ""
            if days and finished:
                try:
                    if (nowdt - parse_iso(finished)).days > days:
                        continue
                except ValueError:
                    pass
            rows.append({
                "id": tid,
                "state": c.get("state") or "",
                "repo": c.get("repo") or "",
                "priority": c.get("priority") or "",
                "agent": claim.get("agent") or res.get("agent") or "",
                "status": res.get("status") or "",
                "running": bool(not res.get("status") and
                                (claim or (c.get("state") == "assigned" and c.get("owner")))),
                "duration_s": float(res.get("duration_s") or 0),
                "finished_at": finished,
            })

        done = [r for r in rows if r["status"] == "done"]
        failed = [r for r in rows if r["status"] == "failed"]
        durations = sorted(r["duration_s"] for r in done if r["duration_s"] > 0)
        rate = (len(done) / (len(done) + len(failed)) * 100) if (done or failed) else 0.0
        median = statistics.median(durations) if durations else 0.0
        p90 = _pct(durations, 90)

        by_agent: dict[str, dict] = defaultdict(
            lambda: {"done": 0, "failed": 0, "running": 0, "durations": []})
        for r in rows:
            key = r["agent"] or "(未领取)"
            slot = by_agent[key]
            if r["status"] == "done":
                slot["done"] += 1
                if r["duration_s"]:
                    slot["durations"].append(r["duration_s"])
            elif r["status"] == "failed":
                slot["failed"] += 1
            elif r["running"]:
                slot["running"] += 1
        by_repo = Counter(r["repo"] or "(未填)" for r in rows)
        # T-0601：机器预检跳过的次数（今日 / 累计）。让「卡一直没人领」有归因 ——
        # 以前只能看到「待领取 N」，看不出是没人有空还是这台机器领不了。
        skips_today = read_machine_skips(today_only=True)
        skips_all = read_machine_skips()
        skip_meta = {
            "machine_skip_today": len(skips_today),
            "machine_skip_total": len(skips_all),
            "machine_skip_tasks": sorted({str(s.get("tid") or "")
                                          for s in skips_today if s.get("tid")}),
        }

        if as_json:
            print(json.dumps({
                "summary": {
                    "tasks": len(rows), "done": len(done), "failed": len(failed),
                    "rate": round(rate, 1), "median_s": round(median, 1),
                    "p90_s": round(p90, 1),
                    "running": sum(1 for r in rows if r["running"]),
                    "merge": sum(1 for r in rows
                                 if r["status"] == "done" and r["state"] != "done"),
                    "ready": sum(1 for r in rows if r["state"] == "ready" and not r["agent"]),
                    "closed": sum(1 for r in rows if r["state"] == "done"),
                    **skip_meta,
                },
                "agents": {k: {"done": v["done"], "failed": v["failed"],
                               "running": v["running"]} for k, v in by_agent.items()},
                "repos": dict(by_repo),
                "tasks": rows,
            }, ensure_ascii=False, indent=2))
            return

        merge = sum(1 for r in rows if r["status"] == "done" and r["state"] != "done")
        print(f"任务 {len(rows)} ｜ 完成 {len(done)} ｜ 失败 {len(failed)} ｜ "
              f"进行中 {sum(1 for r in rows if r['running'])} ｜ 待合入 {merge} ｜ "
              f"待领取 {sum(1 for r in rows if r['state'] == 'ready' and not r['agent'])} ｜ "
              f"已关闭 {sum(1 for r in rows if r['state'] == 'done')}")
        print(f"一次通过率 {rate:.1f}% ｜ 中位耗时 {_fmt_dur(median)} ｜ P90 {_fmt_dur(p90)}")
        # T-0601：机器预检跳过计数（今日 / 累计），让「卡一直没人领」有归因
        print(f"机器预检跳过 {skip_meta['machine_skip_today']} 次（今日）｜ "
              f"{skip_meta['machine_skip_total']} 次（累计）"
              + (f" ｜ 涉及 {', '.join(skip_meta['machine_skip_tasks'][:8])}"
                 if skip_meta["machine_skip_tasks"] else ""))
        if by_agent:
            print("按 agent:")
            for name in sorted(by_agent, key=lambda n: -(by_agent[n]["done"] + by_agent[n]["failed"])):
                v = by_agent[name]
                med = statistics.median(v["durations"]) if v["durations"] else 0
                print(f"  {name:<16} done {v['done']:<3} failed {v['failed']:<3} "
                      f"running {v['running']:<3} 中位 {_fmt_dur(med)}")
        if by_repo:
            print("按仓库: " + "  ".join(f"{k} {v}" for k, v in by_repo.most_common()))

    # -- 复盘摘要 ---------------------------------------------------------- #
    def digest_data(self, days: int = 7) -> dict:
        """汇总最近的结果，把失败原因聚成类。只读，不写任何东西。"""
        self.fetch()
        cards = self.cards()
        cutoff = now() - timedelta(days=days) if days > 0 else None
        rows = []
        for tid, c in cards.items():
            res = self.result_info(tid) or {}
            if not res:
                continue
            finished = res.get("finished_at") or ""
            if cutoff and finished:
                try:
                    if parse_iso(finished) < cutoff:
                        continue
                except ValueError:
                    pass
            rows.append({
                "id": tid, "title": c.get("title") or "",
                "agent": res.get("agent") or "", "status": res.get("status") or "",
                "duration_s": float(res.get("duration_s") or 0),
                "finished_at": finished,
                "error": res.get("error") or "",
                "verify": res.get("verify") or [],
                "repo": c.get("repo") or "",
                "state": c.get("state") or "",
                "out_of_paths": res.get("out_of_paths") or [],
            })
        rows.sort(key=lambda r: r["finished_at"] or r["id"])

        done = [r for r in rows if r["status"] == "done"]
        failed = [r for r in rows if r["status"] == "failed"]
        durs = sorted(r["duration_s"] for r in done if r["duration_s"] > 0)
        total = len(done) + len(failed)

        # 失败归因：从 error 归类，比「失败 3 张」有用得多
        reasons: dict[str, list[str]] = {}
        for r in failed:
            e = r["error"] or "(未说明)"
            if "超时" in e:
                key = "超时（卡可能拆得太大，或环境起不来）"
            elif "verify" in e:
                key = "verify 未通过"
            elif "越界" in e:
                key = "paths 越界（严格模式拦下）"
            elif "推送" in e:
                key = "分支推送失败"
            else:
                key = "其它"
            reasons.setdefault(key, []).append(r["id"])
        for r in done:
            if r["out_of_paths"]:
                reasons.setdefault(
                    "paths 越界（仅警告，未阻断）", []).append(r["id"])

        slow = sorted(done, key=lambda r: -r["duration_s"])[:5]
        # 反复重跑 = 第一版验收就没过。次数记在卡上（retry 会覆盖旧结果，
        # 没法从结果列表里数出来）
        retried = [tid for tid, c in cards.items()
                   if int(c.get("retries") or 0) > 0]

        return {
            "window_days": days,
            "summary": {
                "tasks": len(rows), "done": len(done), "failed": len(failed),
                "pass_rate": round(len(done) / total * 100, 1) if total else 0.0,
                "median_s": round(durs[len(durs) // 2], 1) if durs else 0,
                "p90_s": round(_pct(durs, 90), 1) if durs else 0,
                "slow_count": len(slow),
            },
            "failure_reasons": {k: sorted(set(v)) for k, v in reasons.items()},
            "slowest": [{"id": r["id"], "title": r["title"][:40],
                         "duration_s": round(r["duration_s"], 1),
                         "agent": r["agent"]} for r in slow],
            "retried": sorted(set(retried)),
            "by_agent": {
                a: {"done": sum(1 for r in done if r["agent"] == a),
                    "failed": sum(1 for r in failed if r["agent"] == a)}
                for a in sorted({r["agent"] for r in rows if r["agent"]})
            },
            "tasks": rows,
        }

    def cmd_digest(self, days: int = 7, out: str = "", as_json: bool = False):
        data = self.digest_data(days)
        if as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return data
        s = data["summary"]
        lines = [
            f"# hive 复盘摘要（最近 {days} 天）",
            "",
            f"任务 {s['tasks']} ｜ 完成 {s['done']} ｜ 失败 {s['failed']} ｜ "
            f"一次通过率 {s['pass_rate']}%",
            f"中位耗时 {_fmt_dur(s['median_s'])} ｜ P90 {_fmt_dur(s['p90_s'])}",
            "",
        ]
        if data["failure_reasons"]:
            lines.append("## 失败归因")
            lines.append("")
            for reason, tids in sorted(data["failure_reasons"].items(),
                                       key=lambda kv: -len(kv[1])):
                lines.append(f"- **{reason}**（{len(tids)} 张）：{', '.join(tids)}")
            lines.append("")
        if data["slowest"]:
            lines.append("## 耗时最长（可能是卡拆得不够小）")
            lines.append("")
            for r in data["slowest"]:
                lines.append(f"- {r['id']} {_fmt_dur(r['duration_s'])}"
                             f"（{r['agent']}）{r['title']}")
            lines.append("")
        if data["retried"]:
            lines.append("## 反复重跑的卡（第一版验收就没过）")
            lines.append("")
            lines.append("- " + ", ".join(data["retried"]))
            lines.append("")
        if data["by_agent"]:
            lines.append("## 按 agent")
            lines.append("")
            for a, v in data["by_agent"].items():
                lines.append(f"- {a}: done {v['done']} ｜ failed {v['failed']}")
            lines.append("")
        text = "\n".join(lines)
        if out:
            path = Path(out)
            if path.parent and str(path.parent):
                path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            log(f"复盘摘要已写入 {path}")
        print(text)
        return data

    # -- 手工领取 / 提交 ---------------------------------------------------- #
    def cmd_take(self, tid: str, agent: str, force: bool = False,
                 confirm: bool = False, force_deps: bool = False) -> None:
        """人工领取：claim + assign + 准备 worktree，不启动 worker。

        顺序很关键：**先抢 claim 锁，抢到才 assign**。旧顺序是先写 assign 再 claim，
        抢锁失败时卡已经变成「owner=A、租约却在 B 手上」的半 assigned 状态。claim
        现在带退避重试，失败路径更长了，更不能在重试之前改卡（T-0146）。

        `force=True` 只对本机产物卡（artifacts_on）有意义：机器条件本身可能全部
        满足，拦它的只有「产物在某台机器」。放行必须同时给 `confirm=True`
        （CLI 的 --yes），先打印风险、再写一条 chat 记录（T-0602 红线）。
        """
        self.fetch()
        card = self.card(tid)
        if card.get("state") == SHELVED_STATE:
            raise HiveError(f"{tid} 已搁置，不会被派发；先 hive unshelve {tid} 取消搁置")
        if card.get("state") == "done" or self.result_info(tid):
            raise HiveError(f"{tid} 已经有结果或已关闭")
        # T-0601：锁前机器预检。**必须在 Worker 构造之前** —— Worker.__init__
        # 会 sync_main（fetch），不合格的机器不该为一张领不了的卡付网络代价。
        pre_ok, pre_reasons = machine_preflight(card, agent_cfg_or_empty(self, agent))
        if not pre_ok:
            who = artifacts_on_of(card)
            # 本机产物卡是唯一允许 force 的情形：产物归属不是「能力」，
            # 人明确接受风险时仍应能在别的机器上调试（T-0602）。
            if force and who:
                print(artifact_force_notice(card, agent), flush=True)
                if not artifact_force_allowed(card, agent, force, confirm):
                    raise HiveError(
                        f"{tid} 的结果物只存在于 {who}，--force 需要二次确认："
                        f"确认风险后加 --yes 再执行。卡仍然 ready。")
                chat_artifact_force(tid, agent, who)
            else:
                why = "；".join(pre_reasons) or "本机不满足卡面机器条件"
                record_machine_skip(tid, pre_reasons, agent=agent)
                raise HiveError(
                    f"{tid} 领不了：这台机器不满足卡面的机器硬条件（{why}）。"
                    f"卡仍然 ready，换一台合格的机器照常能领。")
        claim_holder = _claim_holder(self.claim_info(tid))
        if claim_holder and claim_holder != agent:
            raise HiveError(f"{tid} 已被 {claim_holder} 领取")

        w = Worker(self.dir, agent)
        wt = worktree_root(agent, w.cfg, w.state) / tid
        if not claim_holder and not w.claim(tid, project_check=False,
                                            force_deps=force_deps, manual=True):
            # store 模式：Worker.claim 留下了结构化原因，按类别说人话。
            # 「leader 里没这张卡」「集群不可用」绝不能再报成「被别人抢走」。
            failure = getattr(w, "last_claim_error", None)
            if isinstance(failure, StoreCallError):
                raise HiveError(failure.describe(tid))
            info = self.claim_info(tid)
            holder = _claim_holder(info) or "别人"
            raise HiveError(f"{tid} 已被 {holder} 领取，抢不到")

        # 锁到手之后才写入 assigned/owner 和 inbox；claim 失败时这里根本不会执行。
        # store 模式不再把 assign 写回 Git（P2 的预算），卡面在 close 时一次性落最终态。
        if claim_backend() != "store":
            self._assign_local(tid, agent)
            self.commit_and_push(f"take {tid} -> {agent}",
                                 self._card_commit_paths(tid, agent))

        if not (wt / ".hive" / "task.md").exists():
            w.prepare(tid)

        print(f"\n=== {tid} 已领取（{agent}）=== "
              f"\n工作目录: {wt}"
              f"\n任务卡:   {wt / '.hive' / 'task.md'}"
              f"\n完成后写: {wt / '.hive' / 'summary.md'}"
              f"\n提交:     python3 hive.py --dir {self.dir} submit {tid}"
              f"\n（如果这个 agent 的 worker 正在跑，它会自动接手，不用再 submit）\n",
              flush=True)

    def cmd_submit(self, tid: str, keep: bool = False, note: str = "",
                   pr: bool = False) -> int:
        """人工提交（同步）：prepare 负责 commit/push，finish 负责 verify/写结果。

        同步语义与历史版本一致，拆分只为让 MCP 只跑同步段、verify 交给后台
        job（T-0492）：
        返回 0 = 结果已同时落 Git 与 store（store 后端）/ 落 Git（git 后端）；
        返回 1 = 结果写进 leader store 失败（T-0296），Git 侧产物保留。
        """
        ctx = self.prepare_submit(tid, note=note, pr=pr)
        return self.finish_submit(ctx, note=note, keep=keep, pr=pr)

    def prepare_submit(self, tid: str, note: str = "", pr: bool = False) -> dict:
        """提交同步段：校验、commit、push 任务分支；**不跑 verify**。

        返回 finish_submit 需要的上下文。MCP 的 hive_submit 只调这一段，再把
        verify 交给后台 job（T-0492）；因此这里的耗时只应包含 git 操作，不能
        混进任何长命令。
        """
        self.fetch()
        card = self.card(tid)
        if self.result_info(tid):
            raise HiveError(f"{tid} 已经有结果")
        owner = (card.get("owner")
                 or (self.claim_info(tid) or {}).get("agent") or "")
        if not owner:
            raise HiveError(f"{tid} 没有 owner，先 take 或 assign")
        # fencing：人工提交同样不能覆盖别人的租约。没有 claim 时保留兼容
        # （历史用法：assign 后直接改完提交），但结果会标记 lease=missing。
        claim = self.claim_info(tid) or {}
        if claim.get("agent") and claim.get("agent") != owner:
            raise HiveError(
                f"{tid} 的租约属于 {claim.get('agent')}，不是 {owner}；"
                f"拒绝提交（先 unassign/retry，或等当前租约过期）")
        local = load_local_lease(tid) or {}
        if (claim.get("lease_id") and local.get("lease_id")
                and claim.get("lease_id") != local.get("lease_id")):
            raise HiveError(
                f"{tid} 的租约已被接管（lease_id 不匹配），拒绝提交；"
                f"如确认是人工接手，先删除 {_lease_path(tid)} 再试")
        if not claim:
            log(f"警告：{tid} 没有有效 claim 分支，按人工提交继续（结果标记 lease=missing）")
        cfg = self.agent(owner)
        # 仓库与 worktree 路径都走本机解析，不能直读共享 agent 登记里的
        # 别的机器的绝对路径（T-0575：claim 在 A 处建、submit 去 B 处找）。
        # local_repo_path = env > 本机记忆 > 本机 agent > 扫描 > 主控记忆。
        repo = local_repo_path(self, card.get("repo") or "", cfg)
        wt = worktree_root(owner, cfg) / tid
        if not wt.exists():
            raise HiveError(worktree_missing_hint(tid, wt, repo))

        head = rev_parse(wt, "HEAD")
        base = card.get("base") or "main"
        # 越界基线先对齐远端：本地 main 落后 origin/main 时，别人的已 land 提交
        # 会被算进本卡 diff（T-0674）。fetch 不可用就明说"可能误报"。
        scope = fetch_scope_base(wt, base)
        try:
            # 交付口径：已提交（相对 base）+ 未提交的并集。agent 自己 commit 过
            # 时 changed_files() 为空，但它仍然是有效交付（T-0286）。
            changed = delivery_files(wt, base)
            # .hive/ 是运行目录，不是交付物；除非卡面显式点名，否则不参与越界判定
            # （否则每张卡都会被自己的 summary.md 判越界，T-0797 实测踩到）。
            scope_files = delivery_paths(card.get("paths"), changed)
            oop = out_of_paths(card.get("paths"), scope_files)
            if oop:
                real, upstream = split_scope(oop, upstream_landed_files(wt, base))
                if upstream:
                    log(f"{tid} 基线 {scope}：以下 {len(upstream)} 个文件是上游已 land "
                        f"的产物，不计本卡越界：" + ", ".join(upstream[:8]))
                    oop = real
            allow_outside = [str(p).strip().rstrip("/")
                             for p in (card.get("allow_outside_paths") or [])
                             if str(p).strip()]
            outside_allow_used: list[str] = []
            if oop and strict_paths(cfg):
                raise HiveError(
                    "越界改动（严格模式），拒绝提交：" + ", ".join(oop[:8]))
            if oop and allow_outside:
                def _allowed(f: str) -> bool:
                    return any(f == a or f.startswith(a + "/") for a in allow_outside)
                outside_allow_used = [f for f in oop if _allowed(f)]
                oop = [f for f in oop if not _allowed(f)]
                if outside_allow_used:
                    log(f"{tid} 按 allow_outside_paths 显式放行 "
                        f"{len(outside_allow_used)} 个文件（会写进结果留痕）："
                        + ", ".join(outside_allow_used[:8]))
            if oop:
                # T-0797：paths 漏登/越界不能再静默放行。要么把文件补进 paths，
                # 要么在卡面显式声明 allow_outside_paths 并写清理由。
                log(f"{tid} 越界改动 {len(oop)} 个文件（基线 {scope}）："
                    + ", ".join(oop[:8]))
                raise HiveError(
                    "越界改动，拒绝提交：" + ", ".join(oop[:8]) +
                    "。请把文件补进卡面 paths（出题可用 task new --paths-from-diff "
                    "反推），或在卡面加 allow_outside_paths: [文件] 并写明理由；"
                    "不会静默放行。")
            # stage 只加未提交的改动；已提交的无需再 add（也可能已被删除）。
            # 显式 allow_outside_paths 放行的文件也必须进交付，否则「放行」
            # 只放过了检查、没放进分支（T-0797 探针实测踩到）。
            stage_list = delivery_paths(card.get("paths"), changed_files(wt))
            for f in outside_allow_used:
                if f not in stage_list:
                    stage_list.append(f)
            stage_paths(wt, stage_list,
                        [*(card.get("paths") or []), *outside_allow_used])
            if git(["diff", "--cached", "--quiet"], wt, check=False).returncode != 0:
                git([*IDENT, "commit", "-m",
                     f"hive({tid}): {card.get('title', '')} (manual submit)"], wt)
            head = rev_parse(wt, "HEAD")
            # 不只推 origin：origin 可能是交付机上的本机路径裸仓
            # （T-0320 的 g:\github\light），结果写了 done 主控却拿不到分支。
            _, push_failures = push_task_branch(wt, tid, head)
            if push_failures:
                log(f"{tid} 部分网络远端推送失败（结果闸门会核对）："
                    + " | ".join(push_failures))
        except HiveError as e:
            raise HiveError(f"提交/推送失败: {e}")

        return {
            "task": tid, "agent": owner, "card": card,
            "repo_path": str(repo), "wt": str(wt), "head": head,
            "base": base, "changed": changed, "out_of_paths": oop,
            "allow_outside_paths": allow_outside,
            "outside_allow_used": outside_allow_used,
            "claim": claim, "lease_id": str(claim.get("lease_id") or ""),
            "fence": claim.get("fence"), "note": note, "pr": bool(pr),
            "verify": list(card.get("verify") or []),
        }

    def finish_submit(self, ctx: dict, note: str = "", keep: bool = False,
                      pr: bool = False, verify: list | None = None,
                      timed_out: bool = False) -> int:
        """提交收尾段：verify（未传入时现场跑）、结果闸门、写 res 分支 + store。

        `verify` 由后台 job 传入；`timed_out=True` 表示某条 verify 超时中断，
        即使其余通过也按 failed 收，绝不能把卡留在 running（T-0492）。
        """
        tid = str(ctx["task"])
        owner = str(ctx["agent"])
        card = ctx["card"]
        repo = Path(str(ctx["repo_path"]))
        wt = Path(str(ctx["wt"]))
        head = str(ctx["head"])
        base = str(ctx.get("base") or "main")
        changed = list(ctx.get("changed") or [])
        oop = list(ctx.get("out_of_paths") or [])
        allow_outside = list(ctx.get("allow_outside_paths") or [])
        outside_allow_used = list(ctx.get("outside_allow_used") or [])
        paths_amended = paths_amendment_of(self.dir, tid, card)
        claim = ctx.get("claim") or {}
        note = note or str(ctx.get("note") or "")
        pr = bool(pr or ctx.get("pr"))
        if verify is None:
            verify = []
            for cmd in (card.get("verify") or []):
                p = run_verify(cmd, cwd=wt, timeout=verify_timeout_seconds())
                verify.append(verify_entry(cmd, p))
                log(f"{tid} 验证 {p.returncode}: {cmd}")
        ok = (not timed_out) and all(v["code"] == 0 for v in verify)

        # 结果闸门（T-0205）：产结果前校验 head 在远端可获取、零改动非异常。
        # 手动 submit 与 worker 走同一条产结果链路（deepseek-win 等 manual agent
        # 也在这里落地），所以同一套闸门必须在此生效，不能只在 worker 分支里加。
        if ok:
            # 零改动闸门只该拦「该改文件却没改」的卡；paths 为空即验收/台账卡，
            # 天然不产出文件改动（与 _FALLBACK_PATHS 的「验收卡，不改代码」同义），
            # 自动放行，否则「只打 tag / 只做验收」的卡在现版 hive 上永远判不绿。
            allow_empty = bool(card.get("allow_empty_diff")) or not (card.get("paths") or [])
            guard_ok, guard_err = guard_result_head(
                repo, tid, head, allow_empty, changed)
            if not guard_ok:
                ok = False
                error = guard_err
            else:
                error = ""
        else:
            if timed_out:
                bad = next((v for v in verify if v.get("timed_out")), {})
                error = f"verify 超时，已终止: {bad.get('cmd', '')}"
            else:
                error = verify_failure_message(verify)

        summary_file = wt / ".hive" / "summary.md"
        if summary_file.exists() and summary_file.stat().st_size > 0:
            summary = summary_file.read_text(encoding="utf-8").strip()
        elif note:
            summary = note
        else:
            summary = "（人工 submit，未写 summary）"

        started = claim.get("claimed_at") or iso()
        try:
            duration = (now() - parse_iso(started)).total_seconds()
        except ValueError:
            duration = 0.0
        result = {
            "task": tid, "agent": owner, "mode": "manual",
            "status": "done" if ok else "failed",
            "branch": f"task/{tid}", "base": card.get("base") or "main",
            "head": head, "exit_code": 0, "timed_out": bool(timed_out),
            "started_at": started, "finished_at": iso(),
            "duration_s": round(duration, 1), "verify": verify, "summary": summary,
            "error": error,
            "declared_paths": card.get("paths") or [],
            "skills": skills_for_card(self, card),
            "changed_files": changed, "out_of_paths": oop,
            "allow_outside_paths": allow_outside,
            "outside_allow_used": outside_allow_used,
        }
        if paths_amended:
            result["paths_amended"] = {**paths_amended, "at": iso(), "by": owner}
        annotate_result_failure(result)
        if claim.get("lease_id"):
            result["lease_id"] = claim["lease_id"]
        if claim.get("fence") is not None:
            result["fence"] = claim["fence"]
        if not claim:
            result["lease"] = "missing"
        if pr and ok:
            result["pr"] = self.open_pr_for(tid, card, result, repo)
            log(f"{tid} PR: " + (result["pr"].get("url")
                                 or result["pr"].get("error") or "已处理"))
        project = project_of(card)
        commit_file_to_ref(
            self.dir, f"results/{tid}.json",
            json.dumps(result, ensure_ascii=False, indent=2),
            branch_ref("res", tid, project), "origin/main",
            f"result {tid}: {result['status']} by {owner} (manual)", force=True,
        )
        if claim:
            save_local_lease(tid, {**claim, "submitted_at": iso(),
                                   "result_status": result["status"]})
        # 结果落 store：**成功之前不许说成功**（T-0296）。
        # store_result 自带 2s/4s/8s 重试，失败抛 ResultWriteError；这里显式接住，
        # 保留 worktree 与 res/<tid>（Git 侧结果不丢），写清状态，返回非 0。
        store_write_error = ""
        if claim_backend() == "store":
            written, note = record_store_result(
                self.dir, tid, owner, str(claim.get("lease_id") or ""), result)
            if not written:
                store_write_error = note
                result["store_write_error"] = store_write_error
                log(f"{tid} 结果已写入 Git（res/{tid}），但 leader store 未写入：{note}")
                # 把「store 未写」也补进 res/<tid>：看板 / close / land 读的就是这个
                # 文件，只写在日志和 summary 里等于没人看得见。推送失败只 log ——
                # store 挂掉往往伴随网络不通，别让收尾动作再抛一次。
                try:
                    commit_file_to_ref(
                        self.dir, f"results/{tid}.json",
                        json.dumps(result, ensure_ascii=False, indent=2),
                        branch_ref("res", tid, project), "origin/main",
                        f"result {tid}: store write failed (marker)", force=True,
                    )
                except HiveError as e:
                    log(f"{tid} 补写 res/{tid} 标记失败（忽略）: {e}")
                try:
                    marker = (
                        f"\n\n## 结果未落 store（T-0296）\n\n"
                        f"- Git 侧已完成：res/{tid} 分支、task/{tid}（head {head}）\n"
                        f"- store 侧**未写入**：{store_write_error}\n"
                        f"- 影响：看板/claim 的 store 视图看不到结果，租约过期后"
                        f"这张卡可能被重新派发；Git 结果不会丢，`hive land` 读的是"
                        f"Git 侧 res/{tid}，可以照常合入。\n"
                        f"- 下一步：**不要直接重跑 `hive submit {tid}`**"
                        f"（`result_info` 会报「已经有结果」把重跑挡住）；"
                        f"结果已落本地待同步队列，集群恢复后跑 "
                        f"`hive store sync --task {tid}` 补写（幂等，不产生第二条），"
                        f"或 `hive doctor` 体检 / `hive repair --apply` 对齐状态。\n")
                    with open(summary_file, "a", encoding="utf-8") as fh:
                        fh.write(marker)
                except OSError as e:   # 写不了备注也不能再抛出，报错信息已经打出来了
                    log(f"{tid} 写 summary.md 失败（忽略）: {e}")
                print(f"{tid} 提交失败：结果已写入 Git（res/{tid}），"
                      f"但未写入 leader store。\n"
                      f"原因: {store_write_error}\n"
                      f"worktree 已保留: {wt}\n"
                      f"Git 侧结果可由 `hive land {tid} --apply` 正常合入；"
                      f"store 侧已落本地队列，`hive store sync --task {tid}` 补写，"
                      f"或 `hive doctor` / `hive repair --apply` 对齐，"
                      f"不要直接重跑 submit（会被「已经有结果」挡住）。",
                      file=sys.stderr, flush=True)
                # 不删 worktree、不释放租约：未落库还被释放 = 卡被重新派发、
                # 结果彻底没人认领（T-0250 / T-0252 的现场）。
                return 1

        if not keep:
            remove_worktree_dir(repo, wt)

        if claim_backend() == "store":
            store_release(tid, owner, requeue=True)
        else:
            cluster_release_lease(tid)
        print(f"{tid} {result['status']} by {owner}（{result['duration_s']}s）"
              f"\nbranch: task/{tid}  head: {head}\n"
              f"verify: " + ", ".join(f"{v['code']}" for v in verify), flush=True)
        return 0

    # -- 异步提交（T-0492） -------------------------------------------------- #
    def submit_async(self, tid: str, note: str = "", pr: bool = False,
                     keep: bool = True) -> dict:
        """MCP 用：同步段 commit+push 后立即返回，verify 交给后台进程。

        返回 dict（不是退出码）：status=submitting、branch、head、job、log、pid。
        已有活 job 时直接返回它，不重复 push、不重复起进程。
        """
        card = self.card(tid)
        owner = (card.get("owner")
                 or (self.claim_info(tid) or {}).get("agent") or "")
        if not owner:
            raise HiveError(f"{tid} 没有 owner，先 take 或 assign")
        existing = submit_job_status(owner, tid,
                                     has_result=bool(self.result_info(tid)))
        if existing and existing.get("phase") in SUBMIT_JOB_ACTIVE \
                and pid_alive(int(existing.get("pid") or 0)):
            return {
                "status": "submitting", "task": tid,
                "branch": existing.get("branch") or f"task/{tid}",
                "head": existing.get("head") or "",
                "job": str(submit_job_path(owner, tid)),
                "log": existing.get("log") or "",
                "pid": int(existing.get("pid") or 0),
                "phase": existing.get("phase"),
                "verify_total": int(existing.get("verify_total") or 0),
                "existing": True,
            }
        ctx = self.prepare_submit(tid, note=note, pr=pr)
        job_dir = submit_job_root(owner)
        job_path = job_dir / f"{tid}.json"
        log_path = submit_job_log_path(owner, tid)
        acquire_submit_job_lock(tid, job_dir)
        job = {
            "task": tid, "agent": owner, "dir": str(self.dir),
            "repo_path": ctx["repo_path"], "wt": ctx["wt"],
            "head": ctx["head"], "base": ctx["base"],
            "changed": ctx["changed"], "out_of_paths": ctx["out_of_paths"],
            "verify": ctx["verify"], "keep": bool(keep), "pr": bool(pr),
            "note": note, "lease_id": ctx["lease_id"], "fence": ctx["fence"],
            "claimed_at": (ctx["claim"] or {}).get("claimed_at") or "",
            "phase": "verifying", "pid": 0, "started_at": iso(),
            "updated": iso(), "log": str(log_path), "branch": f"task/{tid}",
            "verify_total": len(ctx["verify"]), "verify_index": 0,
        }
        try:
            write_submit_job(job)
        except OSError as exc:
            release_submit_job_lock(tid, job_dir)
            raise HiveError(f"{tid} 后台 job 状态写入失败: {exc}") from exc
        cmd = [sys.executable, str(Path(__file__).resolve()),
               "--dir", str(self.dir), "submit", tid,
               "--run-job", str(job_path), "--keep"]
        kwargs = {
            "stdin": subprocess.DEVNULL, "close_fds": True,
            "cwd": str(ctx["wt"]),
        }
        if os.name == "nt":
            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：父进程退出/控制台关掉
            # 都不能把 verify 带走（T-0492 现场就是 submit 被超时杀掉）
            kwargs["creationflags"] = 0x00000008 | 0x00000200
        else:
            kwargs["start_new_session"] = True
        out = open(log_path, "ab")
        try:
            kwargs["stdout"] = out
            kwargs["stderr"] = out
            p = subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            release_submit_job_lock(tid, job_dir)
            update_submit_job(owner, tid, phase="failed",
                              error=f"后台进程启动失败: {exc}")
            raise HiveError(f"{tid} 后台 verify 进程启动失败: {exc}") from exc
        finally:
            out.close()
        update_submit_job(owner, tid, pid=p.pid)
        log(f"{tid} 已提交并转入后台 verify（pid={p.pid}, log={log_path}）")
        return {
            "status": "submitting", "task": tid,
            "branch": f"task/{tid}", "head": ctx["head"],
            "job": str(job_path), "log": str(log_path),
            "pid": p.pid, "phase": "verifying",
            "verify_total": len(ctx["verify"]),
            "existing": False,
        }

    def run_submit_job(self, job_file: str | Path) -> int:
        """后台 job 入口：只跑 verify + 落结果，不再 commit/push。"""
        job_path = Path(job_file)
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log(f"提交后台任务读取失败: {job_path}（{exc}）")
            return 1
        tid = str(job.get("task") or "")
        agent = str(job.get("agent") or "")
        if not tid or not agent:
            log(f"提交后台任务字段不全: {job_path}")
            return 1
        log(f"{tid} 后台提交开始（{agent}, head={job.get('head')}）")
        job_dir = submit_job_root(agent)
        refresh_submit_job_lock(tid, job_dir)

        def _fail(phase: str, error: str) -> int:
            update_submit_job(agent, tid, phase=phase, error=error, updated=iso())
            log(f"{tid} 后台提交 {phase}：{error}")
            return 1

        try:
            self.fetch()
            if self.result_info(tid):
                update_submit_job(agent, tid, phase="done", updated=iso())
                log(f"{tid} 已有结果，后台提交跳过")
                return 0
            card = self.card(tid)
            wt = Path(str(job.get("wt") or ""))
            if not wt.exists():
                return _fail("failed", f"worktree 不存在: {wt}")
            lease_id = str(job.get("lease_id") or "")
            claim = self.claim_info(tid) or {}
            if claim.get("agent") and claim.get("agent") != agent:
                return _fail("lease_lost", f"租约已被 {claim.get('agent')} 接管")
            if lease_id and claim.get("lease_id") \
                    and lease_id != claim.get("lease_id"):
                return _fail("lease_lost", "lease_id 不匹配（租约被接管）")

            cmds = list(job.get("verify") or [])
            verify: list[dict] = []
            timed_out = False
            w = Worker(self.dir, agent)
            with w.lease_heartbeat(tid, release=False):
                for i, cmd in enumerate(cmds, 1):
                    update_submit_job(agent, tid, phase="verifying",
                                      verify_index=i,
                                      verify_total=len(cmds), updated=iso())
                    try:
                        p = run_verify(cmd, cwd=wt,
                                       timeout=verify_timeout_seconds())
                    except HiveError as exc:
                        timed_out = True
                        verify.append({
                            "cmd": cmd, "code": 124, "timed_out": True,
                            "tail": str(exc).strip().splitlines()[-3:],
                        })
                        log(f"{tid} 后台 verify 超时: {cmd}")
                        break
                    verify.append(verify_entry(cmd, p))
                    log(f"{tid} 后台验证 {p.returncode}: {cmd}")

            claim = self.claim_info(tid) or {}
            if claim.get("agent") and claim.get("agent") != agent:
                return _fail("lease_lost", f"写结果前租约已被 {claim.get('agent')} 接管")
            if lease_id and claim.get("lease_id") \
                    and lease_id != claim.get("lease_id"):
                return _fail("lease_lost", "写结果前 lease_id 不匹配")

            update_submit_job(agent, tid, phase="writing", updated=iso())
            ctx = {
                "task": tid, "agent": agent, "card": card,
                "repo_path": str(job.get("repo_path") or ""), "wt": str(wt),
                "head": str(job.get("head") or ""),
                "base": str(job.get("base") or "main"),
                "changed": list(job.get("changed") or []),
                "out_of_paths": list(job.get("out_of_paths") or []),
                "claim": claim, "lease_id": lease_id,
                "note": str(job.get("note") or ""), "pr": bool(job.get("pr")),
            }
            rc = self.finish_submit(ctx, note=ctx["note"],
                                    keep=bool(job.get("keep", True)),
                                    pr=bool(job.get("pr")),
                                    verify=verify, timed_out=timed_out)
            res = self.result_info(tid) or {}
            phase = "done" if res.get("status") == "done" else "failed"
            update_submit_job(agent, tid, phase=phase, updated=iso(),
                              result_status=str(res.get("status") or ""),
                              error=str(res.get("error") or ""))
            log(f"{tid} 后台提交结束：{res.get('status') or '无结果'}（rc={rc}）")
            return rc
        except Exception as exc:  # noqa: BLE001 后台进程最后一道记录
            update_submit_job(agent, tid, phase="failed",
                              error=f"{type(exc).__name__}: {exc}",
                              updated=iso())
            log(f"{tid} 后台提交异常：{type(exc).__name__}: {exc}")
            return 1
        finally:
            release_submit_job_lock(tid, job_dir, force=True)

    def open_pr_for(self, tid: str, card: dict, result: dict,
                    repo: Path | str | None = None,
                    dry_run: bool = False) -> dict:
        """给已推送的 task/<tid> 建 PR；任何失败都收敛成 {error}，绝不打断任务。"""
        try:
            import hive_pr   # 延迟导入：没有 PR 需求的部署不需要这个模块
        except ImportError:
            return {"error": "缺少 hive_pr.py（把模块放到 hive.py 同目录）"}
        try:
            if repo is None:
                repo = self.code_repo(card.get("repo") or "")
            return hive_pr.create_pr(
                repo, tid, head=f"task/{tid}",
                base=card.get("base") or "main",
                title=hive_pr.build_title(tid, card),
                body=hive_pr.build_body(tid, card, result), dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001  PR 是附加动作，绝不判任务失败
            log(f"{tid} 建 PR 失败（不影响任务）: {exc}")
            return {"error": str(exc)}

    # -- 审计 -------------------------------------------------------------- #
    def cmd_audit(self, tid: str | None = None, all_cards: bool = False,
                  as_json: bool = False) -> list[dict]:
        """比对「agent 说做了什么」和「diff 里真有什么」，给人一页纸的合并前参考。"""
        self.fetch()
        cards = self.cards()
        targets = ([t for t in sorted(cards) if self.result_info(t)]
                   if all_cards else ([tid] if tid else []))
        if not tid and not all_cards:
            raise HiveError("audit 需要给任务号，或加 --all")
        if tid and tid not in cards:
            raise HiveError(f"没有任务 {tid}")

        reports = []
        for t in targets:
            card = cards.get(t)
            if card is None:
                continue
            res = self.result_info(t) or {}
            warns: list[str] = []
            if not (card.get("verify") or []):
                warns.append("任务卡没有写 verify")
            if not (card.get("paths") or []):
                warns.append("没声明 paths，改动范围不受约束")
            if res.get("out_of_paths"):
                warns.append("有越界改动：" + ", ".join(res["out_of_paths"][:8]))
            # 「agent 自己承认没真验」的口供。用正则而不是固定词表：
            # T-0101 写的是「未能启动…未得到实际测试结果」，一个个枚举词永远追不上措辞
            m = CONFESS_RE.search(res.get("summary") or "")
            if m:
                warns.append(f"summary 自称「{m.group(0)}」，验收结论要打折看")
            reports.append({
                "task": t, "title": card.get("title", ""),
                "state": card.get("state"), "result": res.get("status") or "",
                "agent": res.get("agent") or "",
                "declared_paths": card.get("paths") or [],
                "out_of_paths": res.get("out_of_paths") or [],
                "changed_files": res.get("changed_files") or [],
                "verify": [{"cmd": v.get("cmd"), "code": v.get("code")}
                           for v in (res.get("verify") or [])],
                "summary": res.get("summary") or "",
                "risk": "warn" if warns else "ok",
                "warnings": warns,
            })

        if as_json:
            print(json.dumps(reports if all_cards else
                             (reports[0] if reports else {}),
                             ensure_ascii=False, indent=2))
            return reports
        if not reports:
            print("（没有可审计的卡）")
            return reports
        for r in reports:
            print(f"\n=== {r['task']}  {r['title']}")
            print(f"  状态 {r['state']} ｜ 结果 {r['result'] or '无'} ｜ "
                  f"执行者 {r['agent'] or '-'} ｜ 风险 {r['risk']}")
            print(f"  声明改动范围: {', '.join(r['declared_paths']) or '（未声明）'}")
            if r["changed_files"]:
                print(f"  实际改动 {len(r['changed_files'])} 个文件: "
                      f"{', '.join(r['changed_files'][:12])}")
            if r["out_of_paths"]:
                print(f"  越界: {', '.join(r['out_of_paths'])}")
            for v in r["verify"]:
                print(f"  verify [{v['code']}] {v['cmd']}")
            for w in r["warnings"]:
                print(f"  ! {w}")
        return reports

    def _status_summary(self, as_json: bool = False,
                        include_archived: bool = False,
                        tenant_series: set | None = None) -> list[dict]:
        """列表页专用摘要通道（T-0219）。

        只回 10 个字段：`id/title/state/repo/priority/owner/created_at/
        finished_at/summary_head/archived`。**刻意不构造** `verify[]`、
        `result_summary`、`body` —— 这三样占了旧 `status.json` 的绝大部分字节，
        而列表页一个都用不到；要详情请按 id 走 `Hive.card()` / `hive result`。

        `include_archived=False`（默认）只回热卡：冷卡已移出 `tasks/`，
        默认列表里不该再为历史付体积。要看全量索引加 `--include-archived`。
        """
        try:
            import hive_archive as ha
        except ImportError:  # pragma: no cover - 残缺部署（只拷了 hive.py）
            ha = None

        cards = self.cards()
        if tenant_series is not None:
            cards = {tid: c for tid, c in cards.items()
                     if str(c.get("series") or "").strip() in tenant_series}
        if ha is not None and include_archived:
            for tid, c in ha.archived_cards(self.dir).items():
                cards.setdefault(tid, c)

        rows: list[dict] = []
        for tid, c in cards.items():
            archived = bool(c.get("archived"))
            if archived and not include_archived:
                continue
            finished = (ha.card_finished_at(self.dir, c) if ha is not None
                        else str(c.get("updated") or c.get("created") or ""))
            rows.append({
                "id": tid,
                "title": str(c.get("title") or ""),
                "state": str(c.get("state") or ""),
                "repo": str(c.get("repo") or ""),
                "priority": str(c.get("priority") or ""),
                "owner": str(c.get("owner") or ""),
                "created_at": str(c.get("created") or ""),
                "finished_at": finished,
                "summary_head": (ha.card_summary_head(self.dir, c)
                                 if ha is not None else ""),
                "archived": archived,
            })
        rows.sort(key=lambda r: r["id"])

        if as_json:
            # 顶层仍是数组：dashboard 与既有脚本都按 Array.isArray 校验，
            # 摘要通道不能破坏这个契约（要 board 用旧的 --board 路径）。
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return rows
        if not rows:
            print("（还没有任务）")
            return rows
        print(f"摘要：{len(rows)} 张"
              f"{'（含冷卡）' if include_archived else '（只热卡）'}")
        print(f"{'ID':<9} {'STATE':<9} {'REPO':<12} {'PRI':<5} {'ARCH':<5} "
              f"{'FINISHED':<20} TITLE")
        for r in rows:
            print(f"{r['id']:<9} {r['state']:<9} {r['repo']:<12} "
                  f"{r['priority']:<5} {'yes' if r['archived'] else '-':<5} "
                  f"{r['finished_at'][:19]:<20} {r['title'][:40]}")
        return rows

    def _land_probe(self, tid: str, card: dict, res: dict,
                    cards: dict) -> tuple[bool, str, str]:
        """「结果 done」的卡到底能不能 land —— 看板不该只凭结果 JSON 就说待合入。

        以前 `result_status === 'done'` 就进「待合入」列，可结果可能只有 JSON、
        代码分支根本没推到协同服务器（T-0320 / 0324 / 0326）；人复制了合入
        指令，跑出来却是 blocked。这里按 land 的真实前置条件核一遍。

        返回 (ready, block, kind)。kind 给看板分列用：
          dep / branch / repo —— 只是「还没到齐」（依赖未关、分支未同步或未补推），
                                属于待合入，不是异常；
          self-check         —— 结果与分支不是同一棵树 / 零改动，才是要人看的异常。

        T-0425：以前只查 `refs/remotes/<remote>/task/<tid>`（本机跟踪引用），
        主控/看板机的克隆只要还没 fetch（sync-repos 有 1800s 节拍），就会把
        已经推到 Gitea 的分支报成「没有分支，请交付机补推」，把待合入列刷成
        异常列。现在本地没有就逐个远端 `git fetch` 这一个分支（顺带 base），
        拿不到再 `ls-remote` 确认一次；远端确实没有才判 branch。
        """
        for dep in (card.get("depends_on") or []):
            if (cards.get(dep) or {}).get("state") != "done":
                return False, f"依赖未 close: {dep}", "dep"
        try:
            repo = self.code_repo(card.get("repo") or "")
        except HiveError as e:
            return False, str(e), "repo"
        remotes = code_remotes(repo)
        if not remotes:
            return False, "代码仓没有配置远端", "repo"
        base_name = card.get("base") or "main"
        ref = next((f"{n}/task/{tid}" for n in remotes
                    if rev_parse(repo, f"refs/remotes/{n}/task/{tid}")), None)
        if not ref and not status_local_only():
            # 本机跟踪引用可能只是滞后：按远端真实情况再确认一次。
            # T-0798：纯本地模式下这一步整段跳过 —— 连 fetch / ls-remote
            # 都不许起，分支在不在只以本地 refs/remotes/* 为准（T2 会补 fetch）。
            for name in remotes:
                try:
                    git_net(["fetch", "--no-tags", name,
                             f"+refs/heads/task/{tid}:"
                             f"refs/remotes/{name}/task/{tid}",
                             f"+refs/heads/{base_name}:"
                             f"refs/remotes/{name}/{base_name}"], repo)
                except HiveError:
                    pass
                if rev_parse(repo, f"refs/remotes/{name}/task/{tid}"):
                    ref = f"{name}/task/{tid}"
                    break
                # fetch 失败（网络抖动/权限）时再用 ls-remote 判「远端到底有没有」
                if remote_branch_head(repo, f"task/{tid}", name):
                    return True, "", ""
        if not ref:
            return (False,
                    f"远端（{', '.join(remotes)}）都没有 task/{tid} 分支"
                    f"（交付机还没推，或本机还没同步；先 hive sync-repos 再核）",
                    "branch")
        remote_name = ref.split("/", 1)[0]
        base = f"{remote_name}/{base_name}"
        ok, err = guard_land_self_consistency(
            repo, tid, base, res, bool(card.get("allow_empty_diff")),
            task_ref=ref)
        return (True, "", "") if ok else (False, err, "self-check")

    # -- T-0353：统一同步节拍（status / sync-repos 共用） -------------------- #
    def _sync_gate(self, purpose: str = "status", *, force: bool = False,
                   local_remote_sha: str = "") -> dict:
        """把「要不要问 Gitea / 要不要做一次对账」统一交给 hive_lsa 节拍。

        两个入口共用同一个 `hive_repos.SyncThrottle`、同一组
        `LS_REFRESH_S=1800 ±20% jitter` / T0 / T1 信号：

          * ``purpose="status"``     —— 协调仓自动同步窗口（默认状态文件）
          * ``purpose="sync-repos"`` —— 代码仓快进窗口（另一份状态文件）

        分窗口而不是共用一个 seq：一次 `status` 不该让 orchestrate 的代码仓
        同步整整 30 分钟不跑；但两者都遵守同一个节拍口径与防抖下限。
        显式人工调用（CLI `sync-repos`）传 ``force=True``，保持旧行为不缩水。
        """
        if hive_repos is None:  # 残缺部署：没有节流器，退回旧的一次性判定
            return {
                "available": False, "throttle": None,
                "hints": {"disabled": False, "tier": "T2"},
                "decision": {"due": True, "ask_remote": True, "tier": "T2",
                             "reason": "缺少 hive_repos.py，节流器不可用",
                             "now": 0.0, "last_sync_at": 0.0,
                             "next_t2_at": 0.0, "lsdb_seq": 0,
                             "min_interval_s": 60.0,
                             "t2_interval_s": 1800.0, "jitter": 0.20},
            }
        hints = hive_repos.sync_env_hints()
        forced = bool(force or hints["force"])
        basename = (hive_repos.SYNC_STATE_BASENAME if purpose == "status"
                    else hive_repos.SYNC_REPOS_STATE_BASENAME)
        throttle = hive_repos.SyncThrottle(self.dir, state_basename=basename)
        decision = throttle.check(
            tier=hints["tier"], peer_head_sha=hints["peer_head_sha"],
            local_remote_sha=local_remote_sha,
            event=hints["event"], force=forced)
        # 紧急回退阀只关「自动」同步；人工显式跑 sync-repos 不受它影响。
        if hints["disabled"] and not forced:
            decision["due"] = False
            decision["ask_remote"] = False
            decision["reason"] = "HIVE_SYNC_NO_AUTOSYNC=1，自动同步已关闭"
        return {"available": True, "throttle": throttle,
                "hints": hints, "decision": decision}

    def _status_autosync(self) -> tuple[dict, dict, dict]:
        """T-0353：协调仓自动同步 —— 三态判定 + T2/T0 节拍。

        事实账始终是 Git（``cards()`` 读工作区文件），这里只决定要不要让
        本地 HEAD 追平 ``origin/main``，绝不用内存 LSDB 覆盖卡面。

        三态（见 hive_repos.assess_sync_state）：
          * 干净 + 可 ff-only  -> ``git merge --ff-only origin/main``（自动同步）
          * 干净 + 分叉        -> 不 merge，横幅提示人工裁决
          * 脏                 -> **零写操作**：不 fetch、不 merge、不 reset、
                                 不 checkout / stash / clean，连节流记账都不落盘

        远端探测由 hive_lsa 的 T2（1800s ±20% jitter）兜底 + T0 事件 /
        T1 组播 head_sha 变化提前触发驱动；``fetch_if_changed()`` 的
        10s TTL 前置比对原样保留，status 每 20s 一轮不再无条件连 Gitea。

        T-0798：``HIVE_STATUS_LOCAL_ONLY=1`` 时本方法彻底不问远端 ——
        不 ls-remote、不 fetch，只用本地 ``origin/main`` 做三态判定。
        """
        if hive_repos is None:  # 残缺部署（只拷了 hive.py）：只读回落
            # T-0798：纯本地模式连这里的兜底探测也一起关掉。
            if not status_local_only() and fetch_if_changed(self.dir):
                self.fetch()
            head = rev_parse(self.dir, "HEAD") or ""
            remote = rev_parse(self.dir, "origin/main") or ""
            behind = bool(head and remote and head != remote
                          and git(["merge-base", "--is-ancestor",
                                   "origin/main", "HEAD"], self.dir,
                                  check=False).returncode != 0)
            assess = {
                "clean": True, "porcelain": "", "head_sha": head,
                "remote_sha": remote, "behind": behind, "ff_possible": False,
                "diverged": False, "state": "up-to-date", "action": "none",
                "reason": "缺少 hive_repos.py，自动同步不可用", "banner": "",
            }
            decision = {
                "due": False, "ask_remote": False, "tier": "T2",
                "reason": assess["reason"], "now": 0.0, "last_sync_at": 0.0,
                "next_t2_at": 0.0, "lsdb_seq": 0, "min_interval_s": 60.0,
                "t2_interval_s": 1800.0, "jitter": 0.20,
            }
            health = {
                "lsdb_seq": 0, "last_sync_at": "", "last_sync_ts": 0.0,
                "head_sha": head, "remote_sha": remote, "behind": behind,
                "tier": "T2", "reason": assess["reason"],
                "state": assess["state"], "action": "none", "clean": True,
                "autosynced": False, "throttled": False, "next_t2_at": 0.0,
                "t2_interval_s": 1800.0, "jitter": 0.20,
                "min_interval_s": 60.0, "banner": "",
            }
            return assess, decision, health

        allow_dirty_ff = hive_repos.dirty_ff_enabled()
        assess = hive_repos.assess_sync_state(self.dir,
                                              allow_dirty_ff=allow_dirty_ff)
        gate = self._sync_gate("status", local_remote_sha=assess["remote_sha"])
        throttle, decision = gate["throttle"], gate["decision"]
        autosynced = False
        state = None
        sync_error = ""
        lock_repaired: list[str] = []

        # 脏工作区：与传入提交不重叠（DIRTY_FF）时允许 ff；真重叠才零写跳过。
        # 其它脏情形（不可快进 / 算不出重叠）保持老契约：跳过、不写。
        if assess["state"] == hive_repos.DIRTY_WORKTREE:
            decision["due"] = False
            decision["ask_remote"] = False
            decision["reason"] = assess["reason"]
        elif decision["due"] and decision["ask_remote"]:
            # 写之前先自愈陈旧锁：被中断的 fetch/merge 留下的 index.lock
            # 会让之后每一次 merge 都失败，而 status 里完全看不出这回事。
            rep = hive_repos.repair_stale_locks(self.dir)
            lock_repaired = [Path(x["path"]).name
                             for x in (rep.get("repaired") or [])]
            # 只有 T2 到点 / T0 事件 / T1 head_sha 变化才走到这里；
            # fetch_if_changed() 仍做 ls-remote 前置比对 + 10s TTL 缓存。
            # T-0739：没真 fetch 就不重判 —— 三态判定一次 3 个子进程，
            # 原实现无论远端变没变都复算一遍，是重复的 4s 级开销。
            # T-0798：纯本地模式下 fetch_if_changed（ls-remote）与
            # self.fetch()（fetch --prune）整段跳过；节拍仍由 T2/事件决定，
            # 三态判定继续只读本地 refs/remotes/origin/*，语义完全不变。
            fetched = False if status_local_only() else fetch_if_changed(self.dir)
            if fetched:
                self.fetch()
                assess = hive_repos.assess_sync_state(
                    self.dir, allow_dirty_ff=allow_dirty_ff)
            if assess["state"] in (hive_repos.CLEAN_FF, hive_repos.DIRTY_FF):
                # 唯一的写操作：可快进时追平。git 保证不覆盖/丢弃未提交改动
                # （不重叠的原样保留，重叠的 git 自己拒绝）。
                rc, _out, err = hive_repos.git_write(
                    self.dir, ["merge", "--ff-only", "origin/main"],
                    timeout=120.0)
                if rc == 0:
                    autosynced = True
                    assess = hive_repos.assess_sync_state(
                        self.dir, allow_dirty_ff=allow_dirty_ff)
                else:
                    # 以前这里 check=False 静默吞掉：人只看到「一直落后」。
                    sync_error = (err or "").strip()[:600]
                    decision["reason"] = (
                        "快进合并失败：" +
                        (sync_error.splitlines()[0] if sync_error else "未知原因"))
            elif assess["state"] == hive_repos.CLEAN_DIVERGED:
                # 分叉：只 fetch 更新远端 ref，绝不 merge。
                decision["reason"] = assess["reason"]
            state = throttle.commit(
                decision, head_sha=assess["head_sha"],
                remote_sha=assess["remote_sha"], reason=decision["reason"])
        elif decision["due"]:
            # due 但组播 head_sha 与本地一致：零 Gitea 流量，仍记一次窗口。
            state = throttle.commit(
                decision, head_sha=assess["head_sha"],
                remote_sha=assess["remote_sha"], reason=decision["reason"])
        # 窗口未到：直接复用上面那次三态判定。
        # T-0739：原来这里无条件再跑一遍 assess_sync_state（5 个子进程），
        # 与入口那次完全重复，是 status 默认路径最大的一笔纯浪费。

        health = hive_repos.build_sync_health(
            assess, decision, state, autosynced=autosynced,
            throttled=bool(assess["clean"] and not decision["due"]),
            sync_error=sync_error, lock_repaired=lock_repaired)
        return assess, decision, health

    def _status_profile(self, t_start: float, t_cards: float, t_rows: float,
                        t_render: float, n_rows: int) -> None:
        """`status --profile`：把一次扫描的阶段耗时打给人看（T-0706）。

        autosync（fetch + 三态判定）→ cards()（读卡 + res refs）→ 行构造
        （claim/status/land_probe）→ 序列化。557 卡现场前三段分别是
        秒级 / 十几秒 / 几十秒，光看总数分不出该优化谁。
        """
        def _ms(a: float, b: float) -> str:
            return f"{(b - a) * 1000:.0f}ms"

        print(f"[profile] cards+sync={_ms(t_start, t_cards)} "
              f"rows={_ms(t_cards, t_rows)} render={_ms(t_rows, t_render)} "
              f"total={_ms(t_start, t_render)} cards={n_rows}",
              file=sys.stderr, flush=True)

    def _status_print_cached(self, as_json: bool = True) -> None:
        """`status --fast`：只读上次快照，秒级返回并标注新鲜度（T-0706）。"""
        payload, meta = read_status_cache(self.dir)
        if payload is None:
            # 首次运行 / 快照坏了：跑一次完整扫描，但**只写快照不打印**，
            # 免得 `--fast` 的输出形状跟着回落到数组（调用方读 tasks 会炸）。
            log("没有 status 快照（首次运行），退回完整扫描并写快照")
            self.cmd_status(as_json=True, refresh_cache=True)
            payload, meta = read_status_cache(self.dir)
            if payload is None:
                log("写 status 快照失败：本次返回空列表（不带 --fast 可取完整数据）")
                payload = {"tasks": []}
                meta = {"age_s": 0.0, "ttl_s": status_cache_ttl(),
                        "built_at": "", "stale": False}
        if meta.get("stale"):
            started = spawn_status_refresh(self.dir)
            log(f"status 快照已 {meta['age_s']}s（TTL {meta['ttl_s']:g}s）"
                + ("，已在后台刷新" if started else "，后台刷新未启动"))
        rows = payload.get("tasks") or []
        cache_meta = {"age_s": meta.get("age_s", 0.0),
                      "ttl_s": meta.get("ttl_s", status_cache_ttl()),
                      "built_at": meta.get("built_at", ""),
                      "stale": bool(meta.get("stale")),
                      "count": len(rows)}
        if as_json:
            out = {"tasks": rows,
                   "sync_health": payload.get("sync_health") or {},
                   "local_stale": bool(payload.get("local_stale")),
                   "cache": cache_meta}
            if payload.get("board"):
                out["board"] = payload["board"]
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        print(f"[快照] {cache_meta['age_s']}s 前生成（TTL "
              f"{cache_meta['ttl_s']:g}s，{len(rows)} 张卡"
              + ("，已过期，后台刷新中" if cache_meta["stale"] else "")
              + "）；需要最新数据请不带 --fast")
        w = [4, 9, 12, 8, 12]
        print(f"{'ID':<{w[0]}} {'STATE':<{w[1]}} {'STAGE':<{w[2]}} {'OWNER':<{w[3]}} "
              f"{'RESULT':<{w[4]}} TITLE")
        for r in rows:
            print(f"{r.get('id', ''):<{w[0]}} {r.get('state', ''):<{w[1]}} "
                  f"{r.get('stage', ''):<{w[2]}} {r.get('owner', ''):<{w[3]}} "
                  f"{r.get('result', ''):<{w[4]}} {str(r.get('title', ''))[:50]}")

    def cmd_status(self, as_json: bool = False, with_board: bool = False,
                   summary: bool = False, include_archived: bool = False,
                   sync_health_only: bool = False,
                   agent: str | None = None,
                   fast: bool = False, profile: bool = False,
                   refresh_cache: bool = False,
                   tenant: str | None = None) -> None:
        # T-1453：`--tenant <t>` 只输出该租户 series 对应的卡；未知租户报错非零。
        tenant_series: set | None = None
        tenant_name = str(tenant or "").strip()
        if tenant_name:
            if hive_tenant is None:
                raise HiveError("缺少 hive_tenant.py：把它拷到 hive.py 同目录再试")
            try:
                tdata = hive_tenant.load_tenant(self.dir, tenant_name)
            except hive_tenant.TenantError as e:
                raise HiveError(str(e)) from e
            terrs = hive_tenant.validate_tenant_data(tdata, tenant_name)
            if terrs:
                raise HiveError("租户档案字段非法：" + "；".join(terrs))
            tenant_series = {str(x) for x in (tdata.get("series") or [])}
        # T-0706：`--fast` 只读上次快照（秒级）；默认路径完全不变。
        if fast and not refresh_cache and tenant_series is None:
            self._status_print_cached(as_json=as_json)
            return
        t_start = time.perf_counter()
        # T-0353：自动同步必须在 cards() 之前完成，ff-only 后工作区文件
        # 才是最新卡面，看板才读得到别的节点刚 push 的状态。
        assess, decision, health = self._status_autosync()
        # T-0219：列表页走摘要通道，不构造 verify/result_summary 这些详情字段。
        if summary:
            self._status_summary(as_json=as_json,
                                 include_archived=include_archived,
                                 tenant_series=tenant_series)
            return
        # T-0219/T-0739：cards() 的批量预热一次把 res + claim + status 全读回，
        # 失败才在下面补一次批量。原来 res 在这里预热、claim/status 在下一段
        # 再单独起一个 cat-file —— 两个子进程干的是同一件事。
        cards = self.cards(prime_kinds=("res", "claim", "status"))
        if tenant_series is not None:
            cards = {tid: c for tid, c in cards.items()
                     if str(c.get("series") or "").strip() in tenant_series}
        t_cards = time.perf_counter()
        # 逐卡 git show 是 status 的真正瓶颈（248 卡 × 3 类 ref × ~0.3s ≈ 200s+，
        # Windows 进程开销；fetch 本身只要 1s）。autosync 已完成、origin refs
        # 已定，这里一次 cat-file --batch 全读回；失败自动回退逐个读。
        res_cache = dict(getattr(self, "_ref_cache", None) or {})
        # T-0735：spec 一律按卡的项目命名空间生成（过去手写 flat 路径，
        # 非 default 项目的卡全 miss、逐卡回退 git show）。
        if not res_cache:
            specs = status_prime_specs(cards, kinds=("res", "claim", "status"))
            batch = read_ref_files_batch(self.dir, specs)
            self._ref_cache = dict(batch) if batch else {}
        # 读视角滞后：不擅自替用户 merge 脏工作区，但必须把这件事显式标出来。
        # T-0353 起 local_stale 由三态判定的 behind 给出；干净 ff-only
        # 自动同步成功后 HEAD 追平远端，local_stale 自然转 false。
        # 布尔字段保留（旧看板 / MCP 缓存仍在读），语义由 sync_health 补全。
        local_stale = bool(assess["behind"])
        # T-0601：`status --agent <name>` 时逐卡算「这台机器领不领得了」。
        # 不给 agent 时两个字段是 None / []（不适用），老消费者一个字节都不变。
        status_agent: dict | None = None
        if agent:
            status_agent = agent_cfg_or_empty(self, agent)
        rows = []
        for tid, c in cards.items():
            claim = self.claim_info(tid) or {}
            res = self.result_info(tid) or {}
            # 显示态统一从这里推导（T-0435）：`task list` 用的是同一个内核，
            # 以前 status 自己写一版、task list 只读卡面，对同一张卡给出不同答案。
            # 「租约还在、还没结果」仍是 running（看板推导，不写回任务卡）；
            # 搁置时残留的旧 claim 不能把 shelved 翻回 running，这条原样保留。
            state = self.display_state(c, claim, res)
            lease_until = claim.get("lease_until")
            st = self.status_info(tid) or {}   # agent 主动上报的进度（status/<tid>）
            stale = bool(lease_until and not res and parse_iso(lease_until) < now())
            stale_suspected = stale
            if stale and st:
                # worker 刚上报过进度就说明还活着：心跳晚一点不该把正在跑的
                # 任务丢进异常列，也不该让 watchdog 立刻回收。
                try:
                    pushed = parse_iso(st.get("updated_at") or "")
                    if pushed > now() - timedelta(minutes=STALE_GRACE_MINUTES):
                        stale = False
                except (ValueError, TypeError):
                    pass
            budget = task_budget(c, str(c.get("_body") or ""))
            # 只有「有 done 结果、卡面还没关」的卡需要探一次真实可合入性，
            # 避免对 200 张历史卡逐个访问代码仓。
            land_ready = None
            land_block = ""
            land_block_kind = ""
            if res.get("status") == "done" and state not in ("done", "closed"):
                land_ready, land_block, land_block_kind = self._land_probe(
                    tid, c, res, cards)
            # 失败性质：新结果读标注，历史结果按 verify 输出回溯（T-0342/0344）
            fk = result_failure_kind(res)
            # T-0601：机器可领性（只对显式给了 --agent 的调用算）
            m_ok, m_reasons = None, []
            if status_agent is not None and machine_requirements_of(c):
                m_ok, m_reasons = machine_status_of(c, status_agent)
            rows.append({
                "id": tid,
                "state": state,
                "owner": c.get("owner") or "",
                # —— 搁置现场：看板的搁置面板靠这三个字段说清「为什么停、什么时候停」——
                "shelved_at": c.get("shelved_at") or "",
                "shelved_from": c.get("shelved_from") or "",
                "shelve_reason": c.get("shelve_reason") or "",
                # —— T-0188：派发流水线的派生阶段（pending/dispatched/claimed/...）——
                "stage": (dt.board_stage(c) if dt is not None else state),
                "dispatched_to": c.get("dispatched_to") or "",
                "dispatched_at": c.get("dispatched_at") or "",
                "title": c.get("title", ""),
                "repo": c.get("repo") or "",
                # T-0606：项目/系列只读字段，老卡不出现这些键（输出不变）。
                **series_row_fields(c),
                # T-1377：FDE 卡附加字段 + discovery_ok/blocked_reason；老卡不加键。
                **(hive_fde.fde_row_fields(c) if hive_fde is not None else {}),
                "priority": c.get("priority") or "",
                "depends_on": c.get("depends_on") or [],
                "claim": f"{claim.get('agent')}@{claim.get('claimed_at', '')[5:16]}"
                         if claim else "",
                "claim_agent": claim.get("agent") or "",
                "claimed_at": claim.get("claimed_at") or "",
                "lease_until": lease_until or "",
                "lease_id": claim.get("lease_id") or "",
                # 卡面 fence 只在回收/重派时推进；刚被领取时答案在 claim 里。
                # 看板要的是"当前生效的 fencing 序号"，取两者较大值。
                "fence": max(int(c.get("fence") or 0),
                             Hive._fence_of(claim)),
                "claim_fence": Hive._fence_of(claim),
                "result_fence": res.get("fence"),
                "fenced": self.result_fenced(c, res),
                "stale": stale,
                "stale_suspected": stale_suspected,
                # 异常定位：责任 agent 的汇总优先级 claim > owner > 派单 > 结果
                "result_agent": res.get("agent") or "",
                "abnormal_agent": (claim.get("agent") or c.get("owner")
                                   or c.get("dispatched_to")
                                   or res.get("agent") or ""),
                # 时间预算：看板详情里能直接看到「给了多久 / 建议给多久」
                "timeout_minutes": int(c.get("timeout_minutes") or 0),
                "lease_minutes": int(c.get("lease_minutes") or 0),
                "budget_score": budget["score"],
                "budget_timeout": budget["timeout_minutes"],
                "budget_lease": budget["lease_minutes"],
                "budget_note": budget["note"],
                # 看板靠这三个字段区分「结果交了」和「真的能合入」
                "land_ready": land_ready,
                "land_block": land_block,
                "land_block_kind": land_block_kind,
                # T-0353：旧布尔字段保留（旧看板 / MCP 缓存仍在读），
                # 新结构化对象给 T-0354 看板读；两者同时存在。
                "local_stale": local_stale,
                "sync_health": health,
                "result": res.get("status", ""),
                "result_status": res.get("status", ""),
                # 「环境跑不动」与「产物真失败」分开：看板据此换徽标/文案
                "failure_kind": fk["kind"] if fk else "",
                "env_error_hint": fk["hint"] if fk else "",
                "verify_env_errors": fk["items"] if fk else [],
                "result_error": res.get("error") or "",
                # 人工判绿（close --as-done）后结果台账仍是 failed：原文保留不订正，
                # 但看板要明说，别让人以为还有一张失败卡挂在队列里。
                "verdict_mismatch": bool(state in ("done", "closed")
                                        and res.get("status") == "failed"),
                "finished_at": res.get("finished_at") or "",
                "duration_s": res.get("duration_s", 0),
                "head": res.get("head") or "",
                "verify": res.get("verify") or [],
                "summary": ((res.get("summary") or "").splitlines() or [""])[0][:60] if res else "",
                "result_summary": res.get("summary") or "",
                # —— agent 主动上报的进度（主通道 status/<tid>，HTTP 推送在服务端合并）——
                "progress": st.get("progress"),
                "push_state": st.get("state") or "",
                "push_step": st.get("step") or "",
                "push_message": st.get("message") or "",
                "pushed_at": st.get("updated_at") or "",
                "push_source": "git" if st else "",
                # —— T-0601：对 --agent 这台机器的机器可领性 ——
                # machine_ok 为 None 表示「没问过 / 卡上没机器条件」，
                # 不要伪造成 True（那会让看板以为查过了）。
                "machine": machine_requirements_of(c),
                "machine_text": machine_text_of(c),
                "machine_ok": m_ok,
                "machine_reasons": m_reasons,
            })
        t_rows = time.perf_counter()
        if as_json:
            # 顶层**默认仍是数组**：dashboard/app.js 与既有脚本对
            # Array.isArray 硬校验，多一个对象就整页白屏。新字段一律挂在
            # 每一行（local_stale 旧布尔 + sync_health 新对象）上。
            board = None
            if with_board or sync_health_only:
                # 这两种是**显式开启的对象形态**，向后兼容地追加顶层键：
                # 既有 --board 消费者只读 tasks/board，多两个键不影响。
                out = {"tasks": rows,
                       "sync_health": health,
                       "local_stale": local_stale}
                if with_board:
                    board = dt.summarize_board(cards)
                    out["board"] = board
            else:
                out = rows
            # 顺手把这份完整扫描写成快照：`--fast` 读的就是它。
            # 写失败只 log —— 状态查询不该因为磁盘写不进去而失败。
            try:
                extra = {"board": board} if board else None
                write_status_cache(self.dir, {"tasks": rows,
                                              "sync_health": health,
                                              "local_stale": local_stale}, extra)
            except OSError as exc:
                log(f"写 status 快照失败（忽略）：{exc}")
            text = json.dumps(out, ensure_ascii=False, indent=2)
            if profile:
                self._status_profile(t_start, t_cards, t_rows,
                                     time.perf_counter(), len(rows))
            if not refresh_cache:      # 内部刷新入口只写快照，不往 stdout 喷
                print(text)
            return
        # T-0353 三态横幅：脏工作区不许再有「跑 git pull」这种暗示要写
        # 操作的建议，分叉要写明需人工裁决，节流窗口内说明会自动更新。
        # assess_sync_state() 已按三态填好 banner；残缺部署下退回旧文案。
        banner = assess.get("banner") or ""
        if not banner and local_stale:
            banner = (hive_repos.BANNER_THROTTLED if hive_repos is not None
                      else "本地协调仓落后 origin/main，显示的卡面可能不是最新；"
                           "跑 git pull（或 hive sync-repos）后再看状态")
        if banner:
            print(f"[WARN] {banner}")
        if not rows:
            print("（还没有任务）")
            return
        board = dt.summarize_board(cards) if dt is not None else None
        if board and board.get("counts"):
            # 表头上方加一行分组摘要：例如「待分配 4 / 已推送 2 / 在跑 1」
            label = {
                "pending": "待分配", "dispatched": "已推送", "claimed": "已领取",
                "running": "在跑", "done": "已完成", "failed": "失败",
                "conflict": "冲突", "blocked": "挂起", "shelved": "搁置",
            }
            parts = [f"{label.get(s, s)} {n}" for s, n in board["counts"].items()]
            print(f"分组：{' / '.join(parts)}    合计 {board.get('total')}")
        w = [4, 9, 12, 8, 8, 16, 8]
        print(f"{'ID':<{w[0]}} {'STATE':<{w[1]}} {'STAGE':<{w[2]}} {'OWNER':<{w[3]}} "
              f"{'DISPATCHED':<{w[4]}} {'RESULT':<{w[5]}} {'CLAIM':<{w[6]}} TITLE")
        for r in rows:
            print(f"{r['id']:<{w[0]}} {r['state']:<{w[1]}} {r['stage']:<{w[2]}} "
                  f"{r['owner']:<{w[3]}} {r['dispatched_to']:<{w[4]}} "
                  f"{r['result']:<{w[5]}} {r['claim']:<{w[6]}} {r['title'][:50]}")

    # -- 挂起 / 恢复 ------------------------------------------------------- #
    def _set_state(self, tid: str, state: str, reason: str, who: str,
                   keep_owner: bool = False) -> None:
        """把卡改成 needs_review / conflict / blocked，并写进完成备注。"""
        if state not in STATES:
            raise HiveError(f"未知状态 {state!r}（合法值：{', '.join(STATES)}）")
        self.sync_main()
        card = self.card(tid)
        old = card.get("state")
        # 搁置卡是「封存」：block / conflict / needs_review 都不该悄悄把它解锁，
        # 否则它又会回到异常列被人盯着。唯一出口是 unshelve。
        if old == SHELVED_STATE:
            raise HiveError(f"{tid} 已搁置；先 hive unshelve {tid} 才能改成 {state}")
        card["state"] = state
        if not keep_owner and state != "assigned":
            card["owner"] = None if state == "blocked" else card.get("owner")
        body = (card["_body"] + f"\n\n---\n\n**{state}（{iso()}，by {who}）**：{reason}\n")
        self.save_card(card, body)
        self.commit_and_push(f"{state} {tid} by {who}: {reason}",
                             self._card_commit_paths(tid))
        log(f"{tid}: {old} -> {state}（{reason}）")

    def cmd_block(self, tid: str, reason: str = "", who: str = "controller") -> None:
        """挂起一张卡：等外部资源，不是出错。dispatch 和 worker 都会跳过它。"""
        self._set_state(tid, "blocked", reason or "未说明", who)

    def cmd_unblock(self, tid: str, reason: str = "", who: str = "controller") -> None:
        """解除挂起，退回 ready（保留 owner 的话退成 assigned）。"""
        self.sync_main()
        card = self.card(tid)
        if card.get("state") != "blocked":
            raise HiveError(f"{tid} 的状态是 {card.get('state')}，不是 blocked")
        card["state"] = "assigned" if card.get("owner") else "ready"
        # T-0220：人工显式解除挂起 = 重新给自动派发机会，连 dispatch_miss 一起清零；
        # 否则「连续 2 次派发无人领」被自动转 blocked 的卡，解挂后仍永远派不出去。
        if card.get("dispatch_miss"):
            card["dispatch_miss"] = 0
        # 同样要清掉推送痕迹：dispatch 的「刚推送过（TTL 内不重复派）」看的是
        # dispatched_at，不清就会把刚解挂的卡再挡 60 分钟（与 shelve 同一口径）。
        for k in ("dispatched_to", "dispatched_at"):
            card.pop(k, None)
        body = (card["_body"] + f"\n\n---\n\n**unblock（{iso()}，by {who}）**："
                f"{reason or '已解除挂起'}，回到 {card['state']}\n")
        self.save_card(card, body)
        self.commit_and_push(f"unblock {tid} by {who}", self._card_commit_paths(tid))
        log(f"{tid} 已回到 {card['state']}")

    def cmd_retry(self, tid: str, agent: str | None = None, fresh: bool = False) -> None:
        card = self.card(tid)
        project = project_of(card)
        if card.get("state") == SHELVED_STATE:
            raise HiveError(f"{tid} 已搁置，不能重试；先 hive unshelve {tid} 取消搁置")
        if claim_backend() == "store":
            target = agent or card.get("owner") or ""
            store_retry(tid, target)
            log(f"{tid} 已重试（store；结果/租约已清）")
            # 继续走下面的 Git 清理/卡面 assigned，保证 res 分支和旧结果也撤掉。
        if fresh:
            card["fresh"] = True
        self.fetch()
        claim = self.claim_info(tid) or {}
        for ref in (branch_ref("res", tid, project), branch_ref("claim", tid, project)):
            if rev_parse(self.dir, f"origin/{ref}"):
                git_net(["push", "origin", f":refs/heads/{ref}"], self.dir,
                        check=False)
                log(f"已删除 {ref}")
        self._bump_fence(card, claim)
        clear_local_lease(tid)
        card["state"] = "assigned"
        if agent:
            card["owner"] = agent
        # retry 会覆盖上一次的结果，所以重跑次数只能记在卡上 ——
        # 否则 digest 永远看不出「这张卡反复在重跑」
        try:
            card["retries"] = int(card.get("retries") or 0) + 1
        except (TypeError, ValueError):
            card["retries"] = 1
        # 人工显式 retry 不受 max_retries 熔断限制（那是人在明确要求重跑），
        # 但超出额度时提醒一句，免得人自己也没意识到这张卡已经反复失败很多次了。
        if self._retries_left(card) < 0:
            log(f"提醒：{tid} 已重跑 {card['retries']} 次，超过 max_retries="
                f"{self._max_retries(card)}（自动回收早就停了，这次是你手工 retry）")
        self.save_card(card)
        target = card.get("owner")
        if target:
            inbox = self.dir / "inbox" / target
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / f"{tid}.md").write_text(
                f"# {tid} -> {target}\n\nretry_at: {iso()}\n\n"
                f"任务卡：`{card_relpath(tid, project)}`\n",
                encoding="utf-8")
        archived = self.dir / "results" / f"{tid}.json"
        if archived.exists():
            archived.unlink()  # 重新入队时把归档也撤掉，否则 worker 会以为已完成
        self.commit_and_push(f"retry {tid}", self._card_commit_paths(tid, target))
        cluster_release_lease(tid)
        log(f"{tid} 已重新入队 -> {target}")

    def cmd_unassign(self, tid: str, reason: str = "", who: str = "controller") -> None:
        """把任意 in-flight 卡强制退回 ready 池并清空 owner（人工显式版，不受熔断限制）。

        与 cmd_retry 的区别：retry 回到 assigned 并保留 owner（同 agent 续跑）；
        这里回到 ready 且清空 owner（放回任务池，等 dispatch 重新分派给别人）。

        与 watchdog._reenqueue_ready 的区别：watchdog 只在「死掉/孤儿/僵尸/租约过期」
        且熔断额度未用时才回收；这里由人工显式调用，无条件执行——用于「这张卡没死，
        但我想把它拿回来重新分派」的场景（例如自动分配给了一个不合适的 agent）。
        已在 done/closed 的卡是终态，不能退回。
        """
        self.fetch()
        card = self.card(tid)
        project = project_of(card)
        old_owner = card.get("owner") or ""
        if card.get("state") == SHELVED_STATE:
            raise HiveError(f"{tid} 已搁置；要放回待领取请 hive unshelve {tid}")
        if card.get("state") in ("done", "closed"):
            raise HiveError(f"{tid} 已是 {card.get('state')}，无法退回未分配")
        claim = self.claim_info(tid) or {}
        # 清掉 claim / res 分支，让原 agent 失去租约，否则它还会续跑
        for ref in (branch_ref("res", tid, project), branch_ref("claim", tid, project)):
            if rev_parse(self.dir, f"origin/{ref}"):
                git_net(["push", "origin", f":refs/heads/{ref}"], self.dir, check=False)
                log(f"已删除 {ref}")
        self._bump_fence(card, claim)
        clear_local_lease(tid)
        archived = self.dir / "results" / f"{tid}.json"
        if archived.exists():
            archived.unlink()  # 重新入队时把归档也撤掉，否则 worker 会以为已完成
        card["state"] = "ready"
        card["owner"] = None
        body = (card["_body"]
                + f"\n\n---\n\n**unassign（{iso()}，by {who}）**："
                + (f"{reason}，" if reason else "")
                + f"从 {old_owner or '（无主）'} 退回未分配（ready）\n")
        self.save_card(card, body)
        self.commit_and_push(f"unassign {tid}" + (f": {reason}" if reason else ""),
                             self._card_commit_paths(tid))
        cluster_release_lease(tid)
        log(f"{tid} 已退回 ready 并未分配（原 owner={old_owner or '无'}）")

    # -- 误领零成本退出（T-0602） ------------------------------------------- #
    def cmd_bounce(self, tid: str, reason: str = "", agent: str = "",
                   who: str = "") -> dict:
        """误领退出：只清 claim 租约与 store 占位，**不 fetch 代码仓、不碰 worktree/结果物**。

        与 unassign 的区别（为什么需要第二个命令）：
          * unassign 会 fetch 协调仓、删 `res/<tid>`、删归档结果 —— 对「领错了机器」
            来说这些都过头了：结果物可能正是那张卡的全部价值，删了就找不回来；
          * bounce 只做「还锁」：删 claim 分支、清本机租约、store 占位回 ready，
            worktree 原样留着（人还要去里面收拾），`res/<tid>` 与 `results/<tid>.json`
            一律不动，也绝不 `sync_main` 代码仓（避免一次大仓 fetch）。
        必须写清原因并留一条 chat：退出不该是「悄悄退掉」。

        `who="controller"` 是总控入口（可退别人的卡）；普通调用必须是当前 owner。
        """
        reason = str(reason or "").strip()
        if not reason:
            raise HiveError(
                "bounce 需要 --reason：把「为什么领错、卡在哪」写清楚"
                "（会写进卡面备注与 task:<tid> 的 chat）")
        card = self.card(tid)          # 只读本地卡面，不 fetch
        state = str(card.get("state") or "")
        if state == SHELVED_STATE:
            raise HiveError(f"{tid} 已搁置；搁置卡没有租约，要复活请 hive unshelve {tid}")
        if state in ("done", "closed"):
            raise HiveError(f"{tid} 已是 {state}（终态），不能 bounce")

        owner = str(card.get("owner") or "")
        claim = self.claim_info(tid) or {}
        holder = _claim_holder(claim) or owner
        actor = str(agent or who or os.environ.get("HIVE_AGENT") or "").strip()
        if not actor:
            raise HiveError("bounce 需要 --agent <谁在退>（或设置 HIVE_AGENT）")
        if holder and actor.lower() != holder.lower() and who != "controller":
            raise HiveError(
                f"{tid} 的租约/owner 是 {holder}，{actor} 不是当前 owner；"
                f"只有 owner 或总控（--controller）可以 bounce")

        project = project_of(card)
        claim_ref = branch_ref("claim", tid, project)
        deleted: list[str] = []
        # 只删 claim 分支：res（结果物）与 status（进度）都不动。
        if rev_parse(self.dir, f"origin/{claim_ref}"):
            git_net(["push", "origin", f":refs/heads/{claim_ref}"], self.dir,
                    check=False)
            deleted.append(claim_ref)

        clear_local_lease(tid)
        if claim_backend() == "store":
            # 占位回 ready；不 requeue=False —— 这里要的正是「让别人能领」。
            store_release(tid, str(claim.get("agent") or owner or actor),
                          requeue=True)
        self._bump_fence(card, claim)  # 旧 worker 复活写的结果一律作废
        card["state"] = "ready"
        card["owner"] = None
        # 刚被推给某人的痕迹清掉，否则 re-dispatch 会被 TTL 挡住，卡看起来「没人要」。
        for k in ("dispatched_to", "dispatched_at"):
            card.pop(k, None)
        art = artifacts_on_of(card)
        note = (f"\n\n---\n\n**误领退出 bounce（{iso()}，by {actor}）**：{reason}\n\n"
                f"> 只清了 claim 租约与 store 占位；worktree、结果物（res/{tid}）"
                f"与 results/{tid}.json 均未删除，代码仓也没有 fetch。"
                + (f" 本卡结果物只在 {art}。" if art else "") + "\n")
        self.save_card(card, card["_body"] + note)
        self.commit_and_push(
            f"bounce {tid}" + (f": {reason}" if reason else ""),
            self._card_paths(tid, project=project))
        cluster_release_lease(tid)
        chat_artifact_bounce(tid, actor, reason, who=art)
        log(f"{tid} 已误领退出（bounce）→ ready；worktree 与结果物未动")
        return {"task": tid, "state": card["state"], "owner": None,
                "deleted": deleted, "worktree_kept": True, "result_kept": True}

    # -- 搁置：当前做不了、但不想删的卡 ------------------------------------ #
    def _release_card_files(self, tid: str) -> list[str]:
        """释放一张卡占着的运行时文件，返回被删的工作区路径（供精确 stage）。

        搁置和「退回待领取」最大的区别就在这里：卡不打算重排队，所以租约、
        结果、进度上报、收件箱信号都不该继续挂着，否则看板上会残留进度条、
        worker 复活后又来续跑、agent 收件箱里还躺着一张没人做的卡。
        删的全是派生物，Git 历史里都在，审计不丢。
        """
        project = self._project_for(tid)
        # 远端分支：租约 / 结果 / agent 主动上报的进度
        for ref in (branch_ref("claim", tid, project), branch_ref("res", tid, project), branch_ref("status", tid, project)):
            if not rev_parse(self.dir, f"origin/{ref}"):
                continue
            try:
                p = git_net(["push", "origin", f":refs/heads/{ref}"], self.dir,
                            check=False)
                if p.returncode == 0:
                    log(f"已删除分支 {ref}")
                else:
                    log(f"删不掉 {ref}（可能受保护），保留不影响搁置")
            except HiveError as e:
                # 卡面马上就要写成 shelved，删分支只是收口；网络问题不能把一次
                # 成功的搁置报成失败（和 cmd_close 同一口径）。
                log(f"删不掉 {ref}（{str(e).splitlines()[0]}），保留不影响搁置")

        removed: list[str] = []
        archived = self.dir / "results" / f"{tid}.json"
        if archived.exists():
            archived.unlink()
            removed.append(f"results/{tid}.json")
        # 收件箱信号按卡号全扫，不看 owner：改派 / 重试可能给不同 agent 都留过
        # 一份，卡面 owner 也可能已经空了。漏一个就有人对着一张搁置卡发呆。
        inbox_dir = self.dir / "inbox"
        if inbox_dir.exists():
            for sig in sorted(inbox_dir.glob(f"*/{tid}.md")):
                sig.unlink()
                removed.append(sig.relative_to(self.dir).as_posix())
        clear_local_lease(tid)
        return removed

    def cmd_shelve(self, tid: str, reason: str = "", who: str = "controller") -> None:
        """把「当前做不了」的卡封存为 shelved：清场、退出派发池，但保留卡面。

        * 与 unassign 的区别：unassign 是还要做，放回 ready 等别人领；搁置是
          现在做不了，放回去只会占位置、干扰 agent 领取。
        * 与 blocked 的区别：blocked 是「等资源、还得盯着」的异常，看板进异常列、
          doctor 会报；搁置是「情况已知、不用管」的封存，不算挂账。
        * 与 close 的区别：close 是「这张卡不做了」；搁置是「别忘了，以后再说」。
          所以卡面连同现场一起留着，日后可放回待领取 / 另立新卡 / 废弃。
        """
        self._sync_for_commit()
        card = self.card(tid)
        old_state = str(card.get("state") or "?")
        old_owner = str(card.get("owner") or "")
        if old_state in ("done", "closed"):
            raise HiveError(f"{tid} 已是 {old_state}（终态），无需搁置；要重做请 reopen")
        if old_state == SHELVED_STATE:
            raise HiveError(f"{tid} 已搁置；要继续做请 hive unshelve {tid}")

        claim = self.claim_info(tid) or {}
        res = self.result_info(tid) or {}
        # 文件要删，但「当时为什么停、做到哪」必须留在卡面上 —— 这是搁置
        # 而不是删除的唯一理由：半年后翻出来，还认得出这张卡。
        # 搁置会删掉 res/<tid> 分支，而 worker 的结论往往**只**存在那份 summary 里。
        # 所以释放文件之前，把完整结论抄进卡面（折叠块，不干扰日常读卡）——
        # 「不要忘记」不能只留一句 200 字的摘要，更不能指望 git gc 后的孤儿 commit。
        summary_text = str(res.get("summary") or "").strip()
        facts = [f"原状态 {old_state}", f"owner {old_owner or '（无主）'}"]
        if claim:
            facts.append(f"租约 {claim.get('agent') or '?'}"
                         f"（claimed_at={claim.get('claimed_at') or '?'}）")
        if res:
            facts.append(f"结果 status={res.get('status') or '?'}")
        if summary_text:
            facts.append(f"结果摘要已全文抄录在下方（{len(summary_text)} 字）")
        facts.append("已释放 claim/res/status 分支、归档结果、收件箱信号与本机租约")

        paths = self._release_card_files(tid)
        self._bump_fence(card, claim)     # 旧 worker 复活写进来的结果一律作废
        card["state"] = SHELVED_STATE
        card["owner"] = None
        card["shelved_at"] = iso()
        card["shelved_from"] = old_state
        card["shelve_reason"] = reason or "（未填原因）"
        # 派发流水线残留也清掉，免得恢复后看起来像「早已推送给某某」
        for k in ("dispatched_to", "dispatched_at", "dispatch_miss"):
            card.pop(k, None)

        body = (str(card["_body"])
                + f"\n\n---\n\n**搁置（{card['shelved_at']}，by {who}）**："
                + f"{card['shelve_reason']}\n\n> 现场：{'；'.join(facts)}\n"
                + f"\n> 日后处置：`hive unshelve {tid}` 放回待领取 / "
                  f"`hive unshelve {tid} --spawn-new --title ...` 另立新卡 / "
                  f"`hive close {tid}` 废弃。\n")
        if summary_text:
            body += ("\n<details><summary>搁置前的结果摘要（原文；"
                     f"res/{tid} 分支即将释放）</summary>\n\n"
                     + summary_text + "\n\n</details>\n")
        self.save_card(card, body)
        self.commit_and_push(f"shelve {tid}" + (f": {reason}" if reason else ""),
                             [card_relpath(tid, project_of(card)), *paths])
        if claim_backend() == "store":
            # requeue=False：别让 store 把卡顺手改回 ready/blocked，覆盖卡面的 shelved。
            # agent 取 claim 里的持有者（store.release 会校验租约归属，传错会静默失败）。
            store_release(tid, str(claim.get("agent") or old_owner or who),
                          requeue=False)
        else:
            cluster_release_lease(tid)
        log(f"{tid} 已搁置（原状态 {old_state}），运行时文件已释放")

    def cmd_unshelve(self, tid: str, reason: str = "", who: str = "controller",
                     spawn_new: bool = False, title: str = "") -> str:
        """取消搁置：默认放回 ready；spawn_new 时另立新卡、原卡保持搁置。

        返回最终「活过来」的任务号（普通恢复 = tid，另立新卡 = 新 tid）。
        """
        self._sync_for_commit()
        card = self.card(tid)
        if card.get("state") != SHELVED_STATE:
            raise HiveError(
                f"{tid} 当前是 {card.get('state') or '?'}，只有搁置卡能 unshelve")
        if spawn_new:
            return self._spawn_from_shelved(card, reason=reason, who=who,
                                            title=title)

        old_from = str(card.get("shelved_from") or "?")
        for k in ("shelved_at", "shelved_from", "shelve_reason"):
            card.pop(k, None)
        card["state"] = "ready"
        card["owner"] = None
        body = (str(card["_body"])
                + f"\n\n---\n\n**取消搁置（{iso()}，by {who}）**："
                + f"{reason or '（未填原因）'}，从 {old_from} 放回待领取（ready）。\n")
        self.save_card(card, body)
        self.commit_and_push(f"unshelve {tid}" + (f": {reason}" if reason else ""),
                             [card_relpath(tid, project_of(card))])
        log(f"{tid} 已取消搁置，回到 ready（搁置前状态 {old_from}）")
        return tid

    def _spawn_from_shelved(self, card: dict, reason: str, who: str,
                            title: str) -> str:
        """以搁置卡为模板另立一张 ready 新卡，原卡保持搁置。

        「变成另外的任务」往往意味着目标已经变了，直接复活旧卡会带着旧标题、
        旧备注和旧的重试次数。派生新卡更干净；原卡不删（怕忘），由人确认后再 close。
        """
        tid = str(card.get("id") or "")
        new_id = next_task_id(self.dir)
        new_title = (title or "").strip() or f"（由 {tid} 拆分）{card.get('title') or ''}"

        body = (f"> 源自搁置卡 {tid}"
                f"（原因：{card.get('shelve_reason') or '未填原因'}），"
                f"由 {who} 于 {iso()} 另立。原卡仍在搁置区，"
                f"确认不再需要请 `hive close {tid}`。\n\n"
                + str(card.get("_body") or ""))
        keep = ("repo", "base", "priority", "needs", "paths", "locks",
                "verify", "depends_on", "lease_minutes", "timeout_minutes",
                "max_retries")
        new_card = {k: card[k] for k in keep if k in card}
        new_card.update({
            "id": new_id, "title": new_title, "state": "ready",
            "owner": None, "agent": None, "fresh": False, "created": iso(),
            "retries": 0, "dispatch_miss": 0,
        })
        write_card(self.dir / card_relpath(new_id, project_of(card)), new_card, body)
        # 原卡上留一笔，日后翻到旧卡时知道它已经裂变过，不是被忘了
        note = (str(card["_body"])
                + f"\n\n---\n\n**另立新卡（{iso()}，by {who}）**："
                + f"{reason or '（未填原因）'}，已派生 {new_id}（{new_title}）。"
                + f" 本卡仍搁置，确认不再需要请 `hive close {tid}`。\n")
        self.save_card(card, note)
        self.commit_and_push(f"respawn {tid} -> {new_id}",
                             [card_relpath(new_id, project_of(card)),
                              card_relpath(tid, project_of(card))])
        log(f"{tid} 已派生新卡 {new_id}（原卡仍搁置）：{new_title}")
        return new_id

    def cmd_gc(self, minutes: int) -> None:
        self.fetch()
        cutoff = now() - timedelta(minutes=minutes)
        p = git(["for-each-ref", "--format=%(refname)", "refs/remotes/origin/claim/"], self.dir)
        removed = 0
        for ref in p.stdout.split():
            tid = ref.rsplit("/", 1)[-1]
            if self.result_info(tid):
                continue
            info = read_ref_file(self.dir, ref, f"claims/{tid}.json") or {}
            claimed = info.get("claimed_at")
            if not claimed or parse_iso(claimed) > cutoff:
                continue
            short = ref.split("/origin/", 1)[-1] if "/origin/" in ref else ref
            git_net(["push", "origin", f":refs/heads/{short}"], self.dir,
                    check=False)
            log(f"回收过期租约 {tid}（{info.get('agent')} @ {claimed}）")
            removed += 1
        log(f"gc 完成，回收 {removed} 个")

    # -- 看门狗 ------------------------------------------------------------ #
    def _assigned_at(self, card: dict):
        """这张卡被分派的时间。

        `_assign_local` 实际把 `assigned_at` 写在 `inbox/<owner>/<tid>.md`（不在卡
        body），所以优先读那个文件；读不到再退回卡 body（兼容老卡）。
        """
        tid = card.get("id")
        owner = card.get("owner")
        if owner:
            inbox = self.dir / "inbox" / owner / f"{tid}.md"
            if inbox.exists():
                m = re.search(r"^assigned_at:\s*(\S+)",
                              inbox.read_text(encoding="utf-8"), re.MULTILINE)
                if m:
                    try:
                        return parse_iso(m.group(1))
                    except ValueError:
                        pass
        body = card.get("_body") or ""
        m = re.search(r"^assigned_at:\s*(\S+)", body, re.MULTILINE)
        if not m:
            # T-0220：`_assign_local` 现在也把派发时间写在卡面 dispatched_at 上。
            # inbox 信号被清掉/没同步过来时用它兜底，别让看门狗认不出「派了多久」。
            raw = card.get("dispatched_at")
            if isinstance(raw, str) and raw.strip():
                try:
                    return parse_iso(raw.strip())
                except ValueError:
                    return None
            return None
        try:
            return parse_iso(m.group(1))
        except ValueError:
            return None

    @staticmethod
    def _max_retries(card: dict) -> int:
        """这张卡允许被自动回收几次（卡面 max_retries 优先，缺省 DEFAULT_MAX_RETRIES）。

        注意别写成 `card.get("max_retries") or DEFAULT` —— 0 是假值，
        会被误当成「没设置」而退回默认 3，于是 max_retries=0 永远不生效。
        """
        v = card.get("max_retries")
        if v is None or v == "":
            return DEFAULT_MAX_RETRIES
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return DEFAULT_MAX_RETRIES

    @staticmethod
    def _retries_left(card: dict) -> int:
        """还剩几次自动回收额度。<=0 表示额度用尽，该判死转 blocked 了。"""
        try:
            used = int(card.get("retries") or 0)
        except (TypeError, ValueError):
            used = 0
        return Hive._max_retries(card) - used

    def _reenqueue_ready(self, tid: str, reason: str) -> None:
        """把一张 in-flight 卡退回 ready 池：删 claim 分支、清空 owner、+retries、留底备注。

        与 cmd_retry 的区别：retry 回到 assigned 并保留 owner（同 agent 续跑），
        这里回到 ready 且清空 owner（放回任务池，让 dispatch 重新分派）。

        熔断：自动回收额度（max_retries）用尽后不再退回 ready，转 blocked 退出流水线 ——
        否则一张注定失败的卡会被判死→重派→判死无限循环，常驻的 orchestrate 会一直烧 agent。
        人工显式 `hive retry` 不受此限（那是人在明确要求重跑）。
        """
        claim = self.claim_info(tid) or {}
        if claim_backend() == "store":
            store_release(tid, str(claim.get("agent") or ""), requeue=True)
        project = self._project_for(tid)
        ref = branch_ref("claim", tid, project)
        if rev_parse(self.dir, f"origin/{ref}"):
            git_net(["push", "origin", f":refs/heads/{ref}"], self.dir,
                    check=False)
        archived = self.dir / "results" / f"{tid}.json"
        if archived.exists():
            archived.unlink()  # 重新入队时把归档也撤掉，否则 worker 会以为已完成
        card = self.card(tid)
        # fencing：回收即作废旧租约，卡面 fence 必须严格大于旧 claim 的 fence。
        # 旧 worker 复活后写的结果（带旧 fence）在 land 时会被明确拒绝。
        self._bump_fence(card, claim)
        clear_local_lease(tid)
        if self._retries_left(card) <= 0:
            used = card.get("retries") or 0
            mx = self._max_retries(card)
            self._set_state(tid, "blocked",
                            f"自动回收额度用尽（retries={used} / max={mx}），"
                            f"停止自动重派以免无限循环；最后一次判定原因：{reason}。"
                            f"确认后人工 hive retry 或改 max_retries。", who="watchdog")
            log(f"{tid} 自动回收额度用尽（{used}/{mx}），转 blocked 等人工")
            return
        card["state"] = "ready"
        card["owner"] = None
        try:
            card["retries"] = int(card.get("retries") or 0) + 1
        except (TypeError, ValueError):
            card["retries"] = 1
        body = (card["_body"]
                + f"\n\n---\n\n**watchdog 回收（{iso()}）**：{reason}，回到 ready\n")
        self.save_card(card, body)
        self.commit_and_push(f"watchdog reclaim {tid}: {reason}", self._card_commit_paths(tid))
        log(f"{tid} 已退回 ready（{reason}）")

    def _reclaim_dispatch_miss(self, tid: str, minutes: int = 0,
                               accept_mode: bool = False) -> None:
        """回收「派发出去但一直没人领」的卡（T-0220）。

        和 `_reenqueue_ready` 刻意分开：那条路是「领过但死了/掉线」，
        走 retries 熔断；这条路是「压根没人来领」，只累计 `dispatch_miss`。
        动作：
          * `dispatch_miss += 1`；
          * 清掉 `inbox/<agent>/<tid>.md` 残留（否则 agent 还会看到旧信号）；
          * 未到阈值 → 退回 ready（`dispatched_to` 保留，TTL 继续压着不重派）；
            到阈值 → 转 blocked 并在卡体写明「连续 N 次派发无人领取，转人工」。

        **accept_mode=True 的例外（2026-11-07）**：定时任务每小时才醒一轮，
        「暂时没人接」不是派发失败。此时不累计 dispatch_miss（否则两次就转
        blocked 锁死）、不撕 inbox 便条、保留 `dispatched_to`，只把卡退回
        ready 等下一轮接单，并在卡体留痕。`hive accept` 允许接这种
        `state=ready` 但派单对象仍是自己的单。
        """
        card = self.card(tid)
        old_owner = card.get("owner") or ""
        at = self._assigned_at(card)          # 必须在清 owner 之前算（要读 inbox）
        stamp = iso()
        if accept_mode:
            wait_min = minutes
            if at is not None:
                try:
                    wait_min = max(0, int((now() - at).total_seconds() // 60))
                except (TypeError, ValueError):
                    wait_min = minutes
            card["owner"] = None
            card["state"] = "ready"
            note = (f"\n\n---\n\n**接单窗口超时（{stamp}）**：派给 "
                    f"{old_owner or '（无主）'} 后 {wait_min} 分钟未接单；"
                    f"派单关系保留，卡退回 ready 等下一轮定时任务接单，"
                    f"不计 dispatch_miss、不转 blocked。\n")
            self.save_card(card, card["_body"] + note)
            self.commit_and_push(f"watchdog accept-timeout {tid}",
                                 self._card_commit_paths(tid, old_owner))
            log(f"{tid} accept 单 {wait_min} 分钟未接单，退回 ready 等下一轮")
            return
        wait_min = minutes
        if at is not None:
            try:
                wait_min = max(0, int((now() - at).total_seconds() // 60))
            except (TypeError, ValueError):
                wait_min = minutes
        miss = _int_or_zero(card.get("dispatch_miss")) + 1
        card["dispatch_miss"] = miss
        card["owner"] = None
        # 收件箱里那张「你有一张卡」的纸必须撕掉，不然 agent 下一轮还会照着它来领
        if old_owner:
            inbox = self.dir / "inbox" / old_owner / f"{tid}.md"
            if inbox.exists():
                inbox.unlink()
        note = (f"\n\n---\n\n**dispatch_miss（{stamp}）**：第 {miss} 次派发给 "
                f"{old_owner or '（无主）'} 后 {wait_min} 分钟无人领取")
        if miss >= DISPATCH_MISS_BLOCK_AT:
            card["state"] = "blocked"
            body = card["_body"] + note + (
                f"，连续 {DISPATCH_MISS_BLOCK_AT} 次派发无人领取，转人工（不再自动派发）\n")
            self.save_card(card, body)
            self.commit_and_push(f"watchdog block {tid}: dispatch_miss={miss}",
                                 self._card_commit_paths(tid, old_owner))
            log(f"{tid} 连续 {miss} 次派发无人领取，转 blocked 等人工")
            return
        card["state"] = "ready"
        body = card["_body"] + note + "，退回 ready（TTL 内不再重复派发）\n"
        self.save_card(card, body)
        self.commit_and_push(f"watchdog dispatch-miss {tid}", self._card_commit_paths(tid, old_owner))
        log(f"{tid} 派发 {wait_min} 分钟无人领取，退回 ready（dispatch_miss={miss}）")

    def cmd_watchdog(self, minutes: int | None = None, apply: bool = False,
                     as_json: bool = False, orphan_grace: int = 30) -> int:
        """看门狗：找出死掉 / 孤儿 / 僵尸的 in-flight 卡。

        dry-run（默认）只报告、不改动；`--apply` 才把候选卡退回 ready。
        回收的判定（都满足「卡还在 in-flight、且没有 res 结果」为前提）：
          - orphan_running：state=running 但 claim 分支没了（崩溃 / 被 gc 清掉）
          - dispatch_unclaimed：state=assigned 但一直没 claim，且分派时间早于
                             now-HIVE_DISPATCH_UNCLAIMED_MINUTES（默认 10）——
                             累计 dispatch_miss，连续 2 次转 blocked 等人工（T-0220）
          - orphan_assigned：state=assigned 但一直没 claim，且分派时间早于 now-orphan_grace
                             （worker 一直没来领；刚分派的卡在 grace 内不回收，留给它领）
          - zombie：claim 的 agent 没在 agents/ 登记
          - stale：claim 的 lease_until 早于 now-宽限（心跳保证活着的 worker 不会过期）
          - land_lag（只 warn 不回收）：已经有 res 结果却还停在 in-flight，那是 land 的活
        `minutes=None`（默认）时 stale 按卡的时间预算自动给宽限，避免心跳稍晚
        就把还在跑的任务判死；显式传值（含 0=立刻回收）则严格按该值，兼容旧脚本。
        `orphan_grace`（默认 30）只管 orphan_assigned；`dispatch_unclaimed`
        的阈值走环境变量，不新增必填参数（向后兼容）。
        返回将被/已被回收的卡数量。
        """
        self.fetch()
        cards = self.cards()
        nowdt = now()
        # stale 的宽限逐卡计算（见下方 card_grace），不再一刀切 0 分钟。
        ograce = timedelta(minutes=orphan_grace)
        # 每张卡单独算窗口：accept 单用接单窗口（默认 180 分钟），
        # manual/verify 这类定时来接单的放宽到 60 分钟，只有常驻 exec
        # worker 才走 10 分钟快速通道（见 _dispatch_unclaimed_minutes）。
        candidates: list[dict] = []
        for tid, c in cards.items():
            if c.get("state") not in IN_FLIGHT_STATES:
                continue
            if self.result_info(tid) is not None:
                candidates.append({"id": tid, "reason": "land_lag", "action": "warn"})
                continue
            claim = self.claim_info(tid)
            if claim is None:
                if c.get("state") == "running":
                    candidates.append({"id": tid, "reason": "orphan_running", "action": "reclaim"})
                else:  # assigned 但还没 claim：按派单模式分别定时
                    at = self._assigned_at(c)
                    window = self._dispatch_unclaimed_minutes(c)
                    accept_mode = self._is_accept_offer(c)
                    if at is not None and at < nowdt - timedelta(minutes=window):
                        # 常驻 worker 派单 10 分钟没人领记 dispatch_miss；
                        # accept 单是定时任务来接，窗口按 agent 配置放宽，
                        # 超时也只退回待接单，不记 miss、不转 blocked。
                        candidates.append({
                            "id": tid,
                            "reason": ("accept_unclaimed" if accept_mode
                                       else "dispatch_unclaimed"),
                            "action": "reclaim_miss",
                            "accept_mode": accept_mode})
                    elif (at is not None and at < nowdt - ograce
                          and not accept_mode):
                        # 兜底：把阈值调大时仍沿用原 orphan 语义（不记 miss）。
                        # accept 单必须跳过这条：否则 180 分钟窗口会被 45 分钟的
                        # orphan 兜底从后门绕过去（2026-11-07 实测踩到）。
                        candidates.append({"id": tid, "reason": "orphan_assigned",
                                          "action": "reclaim"})
                continue
            agent = claim.get("agent")
            if (agent or "") not in self.agents():
                candidates.append({"id": tid, "reason": "zombie", "action": "reclaim"})
                continue
            lease = claim.get("lease_until")
            if lease:
                # 旧行为：--minutes 默认 0 = 租约刚过期立刻回收。心跳/续租
                # 稍晚一点就把还在跑的任务判死（近期「还在跑就异常」的现场）。
                # 改成按这张卡的时间预算给宽限，近期有进度上报的直接豁免。
                b = task_budget(c)
                extra = max(STALE_GRACE_MINUTES, b["timeout_minutes"] // 6)
                # 不传 --minutes：按卡的时间预算自动给宽限，避免心跳稍晚就误杀；
                # 显式传了（含 0）就严格按用户给的值，保留旧行为与既有脚本兼容。
                card_grace = timedelta(
                    minutes=extra if minutes is None else max(0, minutes))
                try:
                    expired = parse_iso(lease) < nowdt - card_grace
                except ValueError:
                    expired = True
                if expired:
                    st = self.status_info(tid) or {}
                    try:
                        pushed = parse_iso(st.get("updated_at") or "")
                        if pushed > nowdt - timedelta(minutes=STALE_GRACE_MINUTES):
                            expired = False   # agent 还在上报进度，别回收
                    except (ValueError, TypeError):
                        pass
                if expired:
                    candidates.append({"id": tid, "reason": "stale", "action": "reclaim"})

        # 熔断：自动回收额度用尽的，不再退回 ready，改判 blocked 退出流水线
        for c in candidates:
            if c["action"] != "reclaim":
                continue
            card = cards[c["id"]]
            if self._retries_left(card) <= 0:
                c["action"] = "block"
                c["retries"] = int(card.get("retries") or 0)
                c["max_retries"] = self._max_retries(card)

        to_reclaim = [c for c in candidates if c["action"] == "reclaim"]
        to_miss = [c for c in candidates if c["action"] == "reclaim_miss"]
        to_block = [c for c in candidates if c["action"] == "block"]
        if as_json:
            print(json.dumps({
                "candidates": candidates,
                "would_reclaim": (len(to_reclaim) + len(to_miss)) if not apply else 0,
                "would_reclaim_miss": len(to_miss) if not apply else 0,
                "would_block": len(to_block) if not apply else 0,
                "reclaimed": (len(to_reclaim) + len(to_miss)) if apply else 0,
                "blocked": len(to_block) if apply else 0,
            }, ensure_ascii=False, indent=2))
        if not apply:
            for c in candidates:
                tag = {"reclaim": "回收", "reclaim_miss": "回收(无人领)",
                       "block": "转blocked"}.get(c["action"], "提示")
                log(f"[watchdog] {tag} {c['id']}：{c['reason']}")
            log(f"[watchdog] dry-run：{len(to_reclaim) + len(to_miss)} 张将被回收、"
                f"{len(to_block)} 张将转 blocked（--apply 才动手）")
            return len(to_reclaim) + len(to_miss) + len(to_block)
        for c in to_reclaim + to_block:
            self._reenqueue_ready(c["id"], c["reason"])
            verb = "已转 blocked" if c["action"] == "block" else "已回收"
            log(f"[watchdog] {verb} {c['id']}：{c['reason']}")
        for c in to_miss:
            self._reclaim_dispatch_miss(c["id"],
                                        accept_mode=bool(c.get("accept_mode")))
            log(f"[watchdog] 已回收 {c['id']}：{c['reason']}")
        log(f"[watchdog] 完成，回收 {len(to_reclaim) + len(to_miss)} 张、"
            f"转 blocked {len(to_block)} 张")
        return len(to_reclaim) + len(to_miss) + len(to_block)

    # -- 总控进程 ---------------------------------------------------------- #
    def _cluster_gate(self) -> dict:
        """本机在集群里的角色：leader / follower / no-leader / no-cluster。

        `no-cluster` 表示集群没起或不可达，按旧行为继续跑（单机/应急模式）。
        """
        snap = cluster_state()
        if not snap:
            return {"mode": "no-cluster", "term": 0, "leader": {}, "self": {}}
        leader = snap.get("leader") if isinstance(snap.get("leader"), dict) else {}
        me = snap.get("self") if isinstance(snap.get("self"), dict) else {}
        role = str(snap.get("role") or "")
        if role == "leader" and leader.get("id") == me.get("id"):
            mode = "leader"
        elif leader.get("id"):
            mode = "follower"
        else:
            mode = "no-leader"
        return {"mode": mode, "term": int(snap.get("term") or 0),
                "leader": leader, "self": me}

    def _leader_still(self, term: int) -> bool:
        """写动作前复核：还是同一 term 的 leader 才继续。"""
        snap = cluster_state()
        if not snap:
            return False
        leader = snap.get("leader") if isinstance(snap.get("leader"), dict) else {}
        me = snap.get("self") if isinstance(snap.get("self"), dict) else {}
        return (str(snap.get("role") or "") == "leader"
                and leader.get("id") == me.get("id")
                and int(snap.get("term") or 0) == int(term))

    def cmd_orchestrate(self, interval: int = 60, once: bool = False,
                        iterations: int | None = None, dispatch: bool = True,
                        watchdog: bool = True, land: bool = True, doctor: bool = True,
                        sync: bool = True,
                        dispatch_limit: int | None = None, max_land: int | None = None,
                        watchdog_minutes: int = 180, orphan_grace: int = 45,
                        stop_file: str | None = None, as_json: bool = False) -> None:
        """总控进程（脑）：循环跑 看门狗 → 分派 → 合入 → 同步 → 体检，替代人工 drive。

        每轮 tick 顺序：
          1. watchdog --apply（回收死卡 / 孤儿 / 僵尸）
          2. dispatch --apply（把 ready 卡分派给空闲且能力匹配的 exec agent）
          3. land --all --apply（把 verify 全绿、依赖就绪的 done 卡合入并 close）
          4. sync-repos（把本机代码仓快进到 origin 主线，只快进不强制）
          5. doctor（报告问题，不改动）
        单轮内任何子步骤抛 HiveError 都 catch 住、记 log、继续下一轮，绝不整进程崩。
        安全默认：三个写操作本身都是「带 --apply 才真改」，这里显式传了 --apply，
        不引入新的破坏性开关。manual agent 的卡 dispatch 本来就不碰，留给人工。
        sync 只做快进同步，失败不中断整轮（T-0193）。
        """
        total: dict[str, int] = {"reclaimed": 0, "dispatched": 0, "landed": 0,
                                 "synced": 0, "ticks": 0}
        last_skip_log = 0.0
        while True:
            have_cluster = cluster_ensure(self.dir)
            total["ticks"] += 1
            tick = {"tick": total["ticks"], "reclaimed": 0, "dispatched": 0,
                    "landed": 0, "synced": 0, "doctor_ok": True,
                    "role": "", "skipped": ""}
            gate = self._cluster_gate()
            mode, term = gate["mode"], gate["term"]
            if have_cluster and mode == "no-cluster":
                # 集群刚拉起/还没就绪：宁可跳过一轮，也不要在“以为没集群”时重复 land。
                mode, term = "no-leader", 0
            tick["role"] = mode
            if mode in ("follower", "no-leader"):
                tick["skipped"] = mode
                tick["doctor_ok"] = None
            else:
                def can_write() -> bool:
                    # 无集群：旧行为，不拦；有集群：每个写动作前复核 term/leader。
                    return mode != "leader" or self._leader_still(term)

                try:
                    if watchdog and can_write():
                        reclaimed = self.cmd_watchdog(minutes=watchdog_minutes,
                                                     apply=True, orphan_grace=orphan_grace)
                        tick["reclaimed"] = reclaimed
                    if dispatch and can_write():
                        dispatched = self.cmd_dispatch(apply=True, limit=dispatch_limit)
                        tick["dispatched"] = dispatched
                    if land and can_write():
                        res = self.cmd_land(all_tasks=True, apply=True, limit=max_land)
                        ok = [r for r in res if isinstance(r, dict) and r.get("closed")]
                        tick["landed"] = len(ok)
                    if sync and can_write():
                        # T-0353：orchestrate 每 60s 一个 tick，但代码仓同步
                        # 走与 status 同一个 T2(1800s ±20%)/T0 节流器；窗口内
                        # 整个 sync 阶段跳过，不再每 tick 都 ls-remote 打 Gitea。
                        self._sync_repos_throttled = True
                        try:
                            sync_res = self.cmd_sync_repos(quiet=True)
                            tick["synced"] = len(sync_res["results"])
                        finally:
                            self._sync_repos_throttled = False
                    if doctor and can_write():
                        tick["doctor_ok"] = self.cmd_doctor()
                    if mode == "leader" and not self._leader_still(term):
                        tick["skipped"] = "lost-leader"
                        tick["doctor_ok"] = None
                except HiveError as e:
                    log(f"[orchestrate] tick {total['ticks']} 出错（继续）: {e}")
            total["reclaimed"] += tick["reclaimed"]
            total["dispatched"] += tick["dispatched"]
            total["landed"] += tick["landed"]
            total["synced"] += tick["synced"]

            if as_json:
                print(json.dumps(tick, ensure_ascii=False))
            elif tick["skipped"]:
                now = time.time()
                if now - last_skip_log >= 30:
                    log(f"[orchestrate] 本机 {mode}，跳过写动作（{tick['skipped']}）")
                    last_skip_log = now
            else:
                log(f"[orchestrate] tick {total['ticks']} 完成: "
                    f"回收={tick['reclaimed']} 分派={tick['dispatched']} "
                    f"合入={tick['landed']} 同步={tick['synced']} "
                    f"体检={'OK' if tick['doctor_ok'] else '有告警'}")

            if once:
                break
            if iterations and total["ticks"] >= int(iterations):
                log(f"[orchestrate] 已跑满 {iterations} 轮，退出")
                break
            if stop_file and Path(stop_file).exists():
                log(f"[orchestrate] 发现停止文件 {stop_file}，退出")
                break
            time.sleep(interval)

    # -- 分支清理 ---------------------------------------------------------- #
    @staticmethod
    def _default_remote_ref(repo: Path) -> str | None:
        for cand in ("origin/main", "origin/master"):
            if rev_parse(repo, cand):
                return cand
        return None

    @staticmethod
    def _merged_into(repo: Path, branch: str, base: str) -> bool:
        # 真合并（tip 是 base 的祖先）或内容一致（squash 合并后 diff 为空）
        if git_ok(["merge-base", "--is-ancestor", branch, base], repo):
            return True
        return git_ok(["diff", "--quiet", branch, base], repo)

    def cmd_prune(self, repo: str | None = None, apply: bool = False,
                  coord: bool = False) -> None:
        """清理代码仓里已合并的 task/*、verify/* 分支。默认 dry-run。

        `coord=True` 走**协调仓模式**（T-0769）：清理协调仓自己的 `task/<tid>`、
        `res/<tid>` 分支，判据比代码仓多一条「卡已归档」。两种模式互斥，
        代码仓模式的语义一个字节都没改。
        """
        if coord:
            if repo:
                raise HiveError(
                    "prune --coord 清的是协调仓自己，不能再叠加 --repo；"
                    "要清代码仓就去掉 --coord")
            self._prune_coord(apply=apply)
            return
        self.fetch()
        repos = self.repos()
        if repo:
            if repo not in repos:
                raise HiveError(
                    f"没有登记过代码仓 {repo!r}（已知：{', '.join(sorted(repos)) or '无'}）")
            repos = {repo: repos[repo]}
        if not repos:
            log("没有登记任何代码仓（agent 配置的 repos 为空）")
            return
        # 在飞的卡不许碰：有卡没结果的，分支可能正被 worker 写着
        cards = self.cards()
        busy = {tid for tid, c in cards.items()
                if c.get("state") in IN_FLIGHT_STATES
                and not self.result_info(tid)}
        deleted = kept = 0
        for name, path in sorted(repos.items()):
            if not path.is_dir():
                log(f"{name}: 路径不存在 {path}，跳过")
                continue
            git_net(["fetch", "-q", "origin"], path, check=False)
            base = self._default_remote_ref(path)
            if not base:
                log(f"{name}: 找不到 origin/main 或 origin/master，跳过")
                continue
            p = git(["for-each-ref", "--format=%(refname)",
                     "refs/remotes/origin/task/", "refs/remotes/origin/verify/"],
                    path, check=False)
            branches = [r[len("refs/remotes/origin/"):] for r in p.stdout.split()]
            current = git(["branch", "--show-current"], path, check=False).stdout.strip()
            for br in sorted(branches):
                tid = br.split("/", 1)[1] if "/" in br else ""
                if tid in busy:
                    log(f"{name}/{br}: {tid} 在飞，保留")
                    kept += 1
                    continue
                if not self._merged_into(path, f"origin/{br}", base):
                    log(f"{name}/{br}: 未合并进 {base}，保留")
                    kept += 1
                    continue
                if not apply:
                    log(f"[dry-run] {name}/{br}: 已合并，将删除")
                    deleted += 1
                    continue
                d = git_net(["push", "origin", f":refs/heads/{br}"], path,
                            check=False)
                if d.returncode != 0:
                    log(f"{name}/{br}: 远端删除失败（受保护？），保留")
                    kept += 1
                    continue
                if br != current:  # 本地分支也清；还被 worktree 占着就只删远端
                    git(["branch", "-D", br], path, check=False)
                log(f"{name}/{br}: 已删除（已合并进 {base}）")
                deleted += 1
            # 本地 verify/* 遗留：verify 模式不推远端，worktree 删了分支还在。
            # 这种分支随时能被 worker 按 base 重建，删了不丢东西
            loc = git(["for-each-ref", "--format=%(refname)", "refs/heads/verify/"],
                      path, check=False)
            for ref in sorted(loc.stdout.split()):
                br = ref[len("refs/heads/"):]
                tid = br.split("/", 1)[1] if "/" in br else ""
                if tid in busy:
                    continue
                if not apply:
                    log(f"[dry-run] {name}/{br}: 本地遗留，将删除")
                    deleted += 1
                    continue
                d = git(["branch", "-D", br], path, check=False)
                if d.returncode == 0:
                    log(f"{name}/{br}: 本地遗留，已删除")
                    deleted += 1
                # 删不掉说明还被某个 worktree 占着，不动它
        log(f"prune 完成：删除 {deleted}，保留 {kept}"
            + ("" if apply else "（dry-run，加 --apply 才真删）"))

    # -- 协调仓模式 -------------------------------------------------------- #
    def _coord_archived(self, tid: str, hot: dict, cold: dict) -> bool:
        """这张卡算不算「已归档」。

        三条任一成立即可：冷目录（`tasks/archive/*/<tid>.md`）有这张卡；
        热卡卡面写着 `archived: true`；卡已经不在热目录、但结果物还在。
        热目录里躺着、又没标归档的卡**一律不算** —— 它的分支还有复核价值。
        """
        if tid in cold:
            return True
        card = hot.get(tid)
        if card is not None:
            return bool(card.get("archived"))
        return bool(self.result_info(tid))

    def _coord_merged(self, br: str, base: str) -> bool:
        """分支内容是否已经在 main 里（协调仓口径）。

        主判据与代码仓一致：tip 是 base 的祖先（或 diff 为空）。
        对 `res/<tid>` 补一条：结果分支是提交链上的旁支，几乎永远不是 main 的祖先，
        但它的全部价值就是 `results/<tid>.json` 这份文件；只要 main 上同名文件的
        blob 与分支上完全相同，删分支不丢任何东西，就算「已合并」。
        """
        if self._merged_into(self.dir, f"origin/{br}", base):
            return True
        kind, _, tid = br.partition("/")
        if kind != "res" or not tid:
            return False
        on_branch = git(["rev-parse", f"origin/{br}:results/{tid}.json"],
                        self.dir, check=False).stdout.strip()
        on_main = git(["rev-parse", f"{base}:results/{tid}.json"],
                      self.dir, check=False).stdout.strip()
        return bool(on_branch) and on_branch == on_main

    def _prune_coord(self, apply: bool = False) -> None:
        """协调仓模式：清「已归档 + 已合并进 main + 不在飞」的 task/res 分支。

        与代码仓模式的三点不同：
          * 对象是**协调仓自己**（`self.dir`）的 `task/<tid>`、`res/<tid>`；
            `claim/*`、`status/*` 一律不碰（那是 gc 的事）。
          * 多一道「卡已归档」闸门：没归档的卡哪怕已合并也不删。
          * 只删 `task/*`、`res/*` 的远端 + 本地同名分支，**不碰 main**，
            绝不往 main push 任何东西。
        """
        # 先把 origin/* 刷新到最新：判「已合并」用的就是远端引用，
        # 拿旧引用会误删刚被别人改过的分支。
        self.fetch()
        base = self._default_remote_ref(self.dir)
        if not base:
            log("协调仓：找不到 origin/main 或 origin/master，跳过")
            return
        hot = self.cards()
        cold = self.archived_cards()
        busy = {tid for tid, c in hot.items()
                if c.get("state") in IN_FLIGHT_STATES and not self.result_info(tid)}
        p = git(["for-each-ref", "--format=%(refname)",
                 "refs/remotes/origin/task/", "refs/remotes/origin/res/"],
                self.dir, check=False)
        branches = [r[len("refs/remotes/origin/"):] for r in p.stdout.split()]
        current = git(["branch", "--show-current"], self.dir, check=False).stdout.strip()
        deleted = kept = 0
        for br in sorted(branches):
            _kind, _, tid = br.partition("/")
            if not tid:
                continue
            if tid in busy:
                log(f"[coord] {br}: {tid} 在飞，保留")
                kept += 1
                continue
            if not self._coord_archived(tid, hot, cold):
                log(f"[coord] {br}: {tid} 未归档，保留")
                kept += 1
                continue
            if not self._coord_merged(br, base):
                log(f"[coord] {br}: 未合并进 {base}，保留")
                kept += 1
                continue
            if not apply:
                log(f"[coord][dry-run] {br}: 已归档且已合并，将删除")
                deleted += 1
                continue
            d = git_net(["push", "origin", f":refs/heads/{br}"], self.dir,
                        check=False)
            if d.returncode != 0:
                log(f"[coord] {br}: 远端删除失败（受保护？），保留")
                kept += 1
                continue
            if br != current:  # 还被 worktree 占着的本地分支删不掉，只删远端
                git(["branch", "-D", br], self.dir, check=False)
            log(f"[coord] {br}: 已删除（已归档，已合并进 {base}）")
            deleted += 1
        log(f"prune --coord 完成：删除 {deleted}，保留 {kept}"
            + ("" if apply else "（dry-run，加 --apply 才真删）"))


# --------------------------------------------------------------------------- #
# Worker
# --------------------------------------------------------------------------- #

class Worker:
    def __init__(self, hive_dir: str, agent_name: str, keep_worktree=False,
                 hive_state: str | None = None, max_concurrency: int | None = None,
                 open_pr: bool = False, no_cluster: bool = False):
        self.h = Hive(hive_dir)
        self.dir = self.h.dir
        self.name = agent_name
        # T-0604：先把本地已有的 agent 配置里的 projects 注入 fetch。必须在
        # sync_main 之前 —— 否则首次同步仍然全量拉所有组，省网络的目的落空。
        # 本地还没有这份配置（刚被总控登记、还没拉到）时保持全量，等同步后
        # 再按新配置收窄；读不到卡/配置绝不阻断启动。
        try:
            self.h.set_fetch_scope(agent_projects(self.h.agent(agent_name)),
                                   agent=agent_name)
        except HiveError:
            self.h.set_fetch_scope(None, agent=agent_name)
        # 先同步再读配置：agent 的登记信息可能刚由总控推到 main。
        # 用 sync_main 而不是裸 `fetch + reset --hard`：worker 常常跑在**主工作区**上
        # （hive take / work / submit 都是），裸 reset 会把人未提交的已跟踪改动静默抹掉
        # —— 比如正写到一半的 drafts/ 草稿。sync_main 的守卫：对齐或领先就不动工作区，
        # 落后且干净才 reset，落后且脏直接报错（宁可报错也不丢人的改动）。
        self.h.sync_main()
        self.cfg = self.h.agent(agent_name)
        self.h.set_fetch_scope(agent_projects(self.cfg), agent=agent_name)
        self.keep = keep_worktree
        # 定时/一次性领取（work --once --no-cluster）不该顺手把本机集群服务拉起来：
        # 那种模式下我们只要 git 拉取，集群是可选的，拉起反而会在 Windows 冷启动
        # 时制造「未就绪」误报和端口抢占。cmd_work 启动时已经尊重 --no-cluster，
        # 这里让 loop 每轮的 cluster_ensure 也一并尊重它。
        self.no_cluster = no_cluster
        self.state = Path(hive_state or os.environ.get("HIVE_STATE")
                          or DEFAULT_STATE / "agents" / agent_name).expanduser()
        (self.state / "done").mkdir(parents=True, exist_ok=True)
        (self.state / "logs").mkdir(parents=True, exist_ok=True)
        self.cmd = self.cfg.get("command") or ""
        self.launch = self.cfg.get("launch") or ""
        self.mode = self.cfg.get("mode") or ("manual" if self.cfg.get("manual") else "exec")
        self.manual = self.mode == "manual"
        # 并发上限：显式参数优先（start-worker.sh --max-concurrency），否则用 agent
        # 配置的 max_concurrency；1 表示串行（与旧行为逐字一致）。
        # 显式覆盖存下来，_reload_cfg 重读配置时不能把它冲掉（T-0204）。
        self._max_concurrency_override = max_concurrency
        self.max_workers = max(1, int(max_concurrency or self.cfg.get("max_concurrency") or 1))
        if self.mode == "exec" and not self.cmd:
            raise HiveError(f"agent {agent_name} 没配置 command（或设 mode: verify / manual）")
        # 本机各任务的进度缓存，供心跳重推与里程碑更新（不上报就没人知道在干什么）
        self._status: dict[str, dict] = {}
        # 本次进程持有的租约（lease_id/fence）；fencing 校验与心跳复用同一份
        self._lease: dict[str, dict] = {}
        # 推送 task/<tid> 后是否自动建 PR（--pr；失败只记 result["pr"]，不影响任务）
        self.open_pr = bool(open_pr)

    # -- 配置热更新（T-0204） --------------------------------------------- #
    def _reload_cfg(self) -> dict:
        """每次领卡前重读 agents/<name>.json，让新增仓库/能力无需重启即生效。

        2026-10-29 踩到：Worker.__init__ 只在启动时读一次配置，之后总控往
        agents/<name>.json 里加一个新仓库（或改能力标签），正在跑的 worker 完全
        看不到，导致每一张该仓的卡都**瞬间失败**（"没有配置仓库 ... 的本地路径"），
        而且 dispatch 与 worker 双方都不觉得异常。

        配置文件很小，每次 pending / claim 都重读一遍，代价可忽略。读取失败时
        沿用旧配置并留一条日志（不因配置暂时损坏就把整台机器上的 worker 停摆）。
        """
        try:
            cfg = self.h.agent(self.name)
        except HiveError as e:
            log(f"{self.name} 重读配置失败（沿用旧配置）: {e}")
            return self.cfg
        self.cfg = cfg
        # T-0604：热更新项目绑定（总控改 agents/<name>.json 后无需重启 worker）
        self.h.set_fetch_scope(agent_projects(cfg), agent=self.name)
        self.cmd = cfg.get("command") or ""
        self.launch = cfg.get("launch") or ""
        self.mode = cfg.get("mode") or ("manual" if cfg.get("manual") else "exec")
        self.manual = self.mode == "manual"
        # 显式 --max-concurrency 覆盖配置；没显式传才跟着配置走。
        self.max_workers = max(1, int(
            self._max_concurrency_override or cfg.get("max_concurrency") or 1))
        return self.cfg

    # -- 队列 -------------------------------------------------------------- #
    def pending(self) -> list[tuple[str, dict]]:
        # 每次领卡前重读 agent 配置（T-0204）：新增仓库/能力必须无需重启就可见，
        # 否则正在跑的 worker 会拿旧配置去匹配，让整批该仓的卡静默秒败。
        self._reload_cfg()
        if claim_backend() == "store":
            store = local_store()
            if store is None:
                return []
            cards = self.h.cards()
            out = []
            for tid, row in sorted(store.tasks().items()):
                if row.get("owner") != self.name:
                    continue
                if row.get("state") not in ("assigned", "claimed"):
                    continue
                if self.h.result_info(tid):
                    continue
                card = cards.get(tid)
                if not card or card.get("state") in ("done",) + HANDOFF_STATES:
                    continue
                # T-0604：项目闸门先于依赖解析 —— 别组的卡连 depend 都不看。
                if self._project_skip(tid, card):
                    continue
                # T-1378：FDE 卡 Discovery 未签字 → 跳过（只跳过，不改卡状态）。
                if self._fde_skip(tid, card):
                    continue
                if self._dep_gate(tid, card):
                    continue
                out.append((tid, card))
            return out
        inbox = self.dir / "inbox" / self.name
        if not inbox.is_dir():
            return []
        out = []
        cards = self.h.cards()
        for p in sorted(inbox.glob("T-*.md")):
            tid = p.stem
            marker = self.state / "done" / tid
            if marker.exists():
                if self.h.result_info(tid):
                    continue
                marker.unlink()  # 总控已 retry，远端结果被清掉，允许重跑
            if self.h.result_info(tid):
                continue
            claim = self.h.claim_info(tid)
            if claim and claim.get("agent") != self.name:
                continue
            card = cards.get(tid)
            if not card or card.get("state") in ("done",) + HANDOFF_STATES:
                continue
            # T-0604：人工 assign 了跨项目卡也要在这里被挡下，给出可操作原因。
            if self._project_skip(tid, card):
                continue
            # T-1378：FDE 卡 Discovery 未签字 → 跳过（只跳过，不改卡状态）。
            if self._fde_skip(tid, card):
                continue
            if self._dep_gate(tid, card):
                continue
            out.append((tid, card))
        return out

    def _fde_skip(self, tid: str, card: dict) -> bool:
        """T-1378：FDE 卡未签字就跳过派发/领取（只跳过，绝不改卡状态）。"""
        reason = (hive_fde.fde_block_reason(card)
                  if hive_fde is not None else "")
        if not reason:
            return False
        log(f"{tid} 未通过 Discovery 签字门禁，跳过领取"
            f"（不 push claim、不建 worktree）：{reason}")
        return True

    def _project_skip(self, tid: str, card: dict) -> bool:
        """项目不符就跳过（只跳过领取，绝不改卡状态）。"""
        ok, why = project_gate(card, getattr(self, "cfg", None) or {})
        if ok:
            return False
        log(f"{tid} 项目不符，跳过领取（不 push claim、不建 worktree）：{why}")
        return True

    def _dep_done(self, dep: str) -> bool:
        res = self.h.result_info(dep)
        return bool(res and res.get("status") == "done")

    def _dep_gate(self, tid: str, card: dict) -> "list[str]":
        """依赖闸门：缺依赖照旧不领；跨项目的依赖**必须告警**，不许当无依赖。

        依赖卡在别组时本机根本 fetch 不到它的卡面/结果，所以「看不见」
        不等于「已完成」。这里只提示总控确认，不擅自把依赖判成通过。
        """
        deps = list(card.get("depends_on") or [])
        if not deps:
            return []
        projects = agent_projects(getattr(self, "cfg", None) or {})
        warned = getattr(self, "_warned_deps", None)
        if warned is None:
            warned: set[str] = set()
            self._warned_deps = warned
        h = getattr(self, "h", None)
        for dep in deps:
            dep_project = (h._project_for(dep) if h is not None else DEFAULT_PROJECT)
            if dep_project not in projects and dep not in warned:
                warned.add(dep)
                log(f"⚠ {tid} 依赖 {dep} 属于项目 {dep_project}，本机未加入；"
                    "依赖卡不可见，依赖关系无法在本机判断，需总控确认"
                    "（不会静默当作无依赖）")
        missing = [d for d in deps if not self._dep_done(d)]
        if missing:
            log(f"{tid} 依赖未完成: {missing}")
        return missing

    # -- 领取 -------------------------------------------------------------- #
    def _ingest_missing_card(self, tid: str) -> bool:
        """leader store 缺这张卡时，把本机 Git 卡面补登记进去。

        数据来自 follower（它的协调仓已是最新），写入与复制由 leader 完成，
        所以所有副本会一起补齐，而不是只改本机副本。

        T-0423：优先用 ``origin/main`` 的卡面。补登记是为了让 leader 拿到
        **完整**定义（lease_minutes / timeout_minutes 等），拿工作区里那份
        陈旧的卡去补，等于把「缺字段」也一起补进 store。
        """
        try:
            repo = getattr(self, "dir", None)
            card = (card_from_origin(repo, tid) if repo is not None else None) \
                or self.h.card(tid)
        except HiveError as exc:
            log(f"{tid} 补摄入失败：读不到卡面 {exc}")
            return False
        # _body / _path 是 parse_card 的内部字段，不该跨机器送进 store
        clean = {k: v for k, v in card.items()
                 if not str(k).startswith("_")}
        try:
            store_ingest_card(tid, clean)
            log(f"{tid} 已补摄入 leader store（原缺卡）")
            return True
        except StoreCallError as exc:
            # 旧版 leader 还没有 ingest 动作。退回现成的 store/assign 兜底：
            # follower 先升级也能自愈，不必等 leader 重启。是否属于「版本
            # 不支持」由 _classify_store_error 统一判定，这里只认 kind。
            if exc.kind != "unsupported":
                log(f"{tid} 补摄入失败：{exc}")
                return False
        try:
            store_assign(tid, self.name)
            log(f"{tid} 已用 store/assign 补登记（leader 尚不支持 ingest）")
            return True
        except HiveError as exc:
            log(f"{tid} 补登记失败：{exc}")
            return False

    def _confirm_store_lease(self, tid: str, out: dict, minutes: int) -> None:
        """T-0423：领到租约后回写确认 store 的 lease_until 与卡面一致。

        leader 侧 `store/claim` 对**缺省的** lease_minutes 有 10 分钟默认值
        （`hive_cluster._store_op_for`），旧版 leader 还可能只认自己的口径。
        与其等十分钟后被看板判成跑飞，这里当场比对：明显短了就用续租把差额
        补回去，并把这件事写进日志——「卡面 300、实际 10」必须留痕。

        续租是**从当前到期时间往前加**（`Store.renew`），所以补的是差额而不是
        整个分钟数，否则一次纠正就变成 300+10。
        """
        claim = (out or {}).get("claim") or {}
        lease_id = str(claim.get("lease_id") or "")
        try:
            until = float(claim.get("lease_until"))
        except (TypeError, ValueError):
            return                      # 老 leader 不回 lease_until：无从比对
        got = (until - time.time()) / 60.0
        if got >= minutes * 0.9:        # 减去网络与时钟抖动，别为几秒反复纠正
            return
        deficit = max(1, int(math.ceil(minutes - got)))
        log(f"{tid} 租约不一致：卡面 {minutes} 分钟，store 实际 {got:.0f} 分钟；"
            f"按卡面补 {deficit} 分钟")
        if not lease_id:
            return
        try:
            store_lease(tid, self.name, lease_id, deficit)
        except HiveError as exc:
            log(f"{tid} 租约纠正失败（不阻断领卡）: {exc}")

    def claim(self, tid: str, project_check: bool = True,
              force_deps: bool = False, manual: bool = False) -> bool:
        """抢 claim/<tid> 锁：失败后带抖动指数退避，区分「被抢」和「暂时失败」。

        * 已被别人领取（fetch 后能确认 claim 有主）：不重试，立即把持有者
          报给调用方（预检到返回 False，抢锁过程中确认则抛 HiveError）；
        * stale ref / timeout / 5xx：先 fetch 刷新引用，再退避重试。总次数由
          HIVE_CLAIM_MAX_RETRIES 控制，超了抛 HiveError（绝不无限退避）；
        * push 的原子性完全不动：仍然是普通 push，非快进拒绝就是拒绝，绝不 force。

        T-0601：**进函数第一件事**就是机器预检（纯读、零副作用）。主循环的
        `preflight_pending` 已经先筛过一轮，这里再判一次是为了兜住直接调用
        `Worker.claim` 的路径（`hive claim` / `hive take` / MCP `hive_claim`）——
        预检绝不能只挂在循环上，否则换个入口就能绕过去。**预检不替代 push**：
        真正的锁仍然是下面那次 push。
        """
        self._reload_cfg()  # T-0204：领卡前也刷新配置，与 pending 口径一致
        self.last_claim_error = None   # 失败原因留给调用方说人话，别只回一个 False
        # T-0601：锁前预检。必须在任何 fetch / push / worktree 之前 ——
        # 这里连 `self.h.card()` 都是本地文件读，不产生网络与磁盘副作用。
        try:
            card_for_gate = self.h.card(tid)
        except HiveError:
            card_for_gate = None       # 读不到卡就交给后面的既有路径报错
        if card_for_gate:
            # T-1378：Discovery 签字门禁（锁前、纯读、零副作用）。FDE 卡未签字
            # （discovery_ref 为空 / pending / expired / unreferenced）拒绝领取；
            # 老卡没有 FDE 字段，fde_block_reason 恒为空串，行为不变。
            # 不建 worktree、不 push claim、不写租约/占位、不消耗重试。
            fde_reason = (hive_fde.fde_block_reason(card_for_gate)
                          if hive_fde is not None else "")
            if fde_reason:
                log(f"{tid} 未通过 Discovery 签字门禁，拒绝领取"
                    f"（不 push claim、不建 worktree）：{fde_reason}")
                self.last_claim_error = StoreCallError(
                    f"{fde_reason}（FDE 卡需 discovery_ref 非空且 "
                    f"discovery_status=signed）",
                    kind="fde", code="E_FDE_UNSIGNED")
                return False
            # `getattr` 而不是 `self.cfg`：有些测试（和将来的轻量调用方）用
            # `object.__new__(Worker)` 只挂 `name` / `h`，没有跑过 `__init__`。
            # 预检是只读前置检查，不该因为夹具少挂一个属性就把领取路径打断。
            ok, reasons = machine_preflight(card_for_gate,
                                            getattr(self, "cfg", None) or {})
            if not ok:
                why = "；".join(reasons) or "本机不满足卡面机器条件"
                log(f"{tid} 机器条件不满足，拒绝领取（不 push claim、不建 worktree）：{why}")
                record_machine_skip(tid, reasons, agent=self.name)
                self.last_claim_error = StoreCallError(
                    f"{tid} 的机器条件与本机不符：{why}",
                    kind="machine", code="E_MACHINE_MISMATCH")
                return False
            # T-0802：依赖闸门必须和机器/项目闸门同层（锁前、纯读），否则
            # `hive claim` / `hive take` / MCP `hive_claim` 三个显式入口都能绕过
            # `_dep_gate`——它此前只挂在自动循环的候选列表 `_claimable()` 上。
            missing = self._dep_gate(tid, card_for_gate)
            self._force_deps = False
            if missing:
                statuses = {
                    d: ((self.h.result_info(d) or {}).get("status") or "missing")
                    for d in missing
                }
                detail = "、".join(f"{d}={s}" for d, s in statuses.items())
                if not force_deps:
                    log(f"{tid} 依赖未完成，拒绝领取（不 push claim、不建 worktree）：{detail}")
                    self.last_claim_error = StoreCallError(
                        f"{tid} 依赖未完成: {missing}（当前 {detail}）；"
                        f"确需强领用 --force-deps",
                        kind="deps", code="E_DEPS")
                    return False
                # 自动 work 循环绝不允许强领；只有人明确指定了这张卡才放行，
                # 且必须打醒目告警 + 把标记透传给 store（事后可审计）。
                if not manual:
                    log(f"{tid} 自动 work 循环不允许强领未完成依赖：{detail}")
                    self.last_claim_error = StoreCallError(
                        f"{tid} 依赖未完成: {missing}（当前 {detail}）；"
                        f"自动领取不允许强领，请人工处理",
                        kind="deps", code="E_DEPS")
                    return False
                log(f"⚠ {tid} 依赖未完成仍强领（人工 --force-deps）：{detail}；"
                    f"结果需总控确认，store ops 会带 force_deps 标记")
                self._force_deps = True
            # T-0604：项目闸门同样锁前、同样兜住所有直接调用 claim 的入口。
            # 被人工 assign 了跨项目卡时在这里拒绝并说清原因。
            proj_ok, proj_why = project_gate(
                card_for_gate, getattr(self, "cfg", None) or {})
            if not proj_ok:
                if project_check:
                    log(f"{tid} 项目不符，拒绝领取（不 push claim、不建 worktree）：{proj_why}")
                    self.last_claim_error = StoreCallError(
                        f"{tid} {proj_why}", kind="project", code="E_PROJECT_MISMATCH")
                    return False
                # 显式人工领取（hive claim/take）里的 project_check=False：
                # 人已经明确指定了这张卡，照办但要留痕，不能静默跨组。
                log(f"⚠ {tid} 由人工显式领取，跨过项目闸门：{proj_why}")
            # T-0797：卡面 paths 领取前后被改过必须留痕，否则越界检测建立在
            # 一份「事后已经自洽」的路径白名单上。这里只提醒；正式记录在结果里。
            try:
                amend = paths_amendment_of(getattr(self.h, "dir", None),
                                           tid, card_for_gate)
            except Exception as exc:      # 只读诊断，绝不能把领取打断
                amend = None
                log(f"{tid} paths 变更检测跳过（{exc}）")
            if amend:
                log(f"⚠ {tid} 卡面 paths 相对创建时被改过："
                    f"+{amend['added'] or '[]'} -{amend['removed'] or '[]'}"
                    f"（提交时会写进结果 paths_amended）")
        if claim_backend() == "store":
            info = self.h.claim_info(tid)
            holder = _claim_holder(info)
            if holder and holder != self.name:
                log(f"{tid} 已被 {holder} 领取，不重试")
                self.last_claim_error = StoreCallError(
                    f"{tid} 已被 {holder} 领取", kind="taken", code="E_TAKEN")
                return False
            # T-0423：租约分钟数不能只看工作区那份卡面——本机协调仓落后于
            # main 时卡面还是旧的一版（没有 lease_minutes），会静默退回 10 分钟
            # 兜底，然后「卡面 300、实际 10」被看板判成跑飞。这里按
            # 「工作区卡面 → origin/main 卡面 → STORE_LEASE_MINUTES」取值。
            # 卡面读不到（新卡本机还没有）不算失败：交给 store 的缺卡自愈去补。
            try:
                local_card = self.h.card(tid)
            except HiveError:
                local_card = None
            minutes = store_lease_minutes_for(getattr(self.h, "dir", None),
                                              tid, local_card)
            # T-0601：本机机器声明的稳定指纹，透传给 leader 做锁上二次复核
            # （旧 leader 不认这个字段，忽略即可）。
            #
            # 只在**卡上真有机器条件**时才带：没有条件的卡 leader 那一层直接放行，
            # 多传一个字段既没用、又会让「没有 machine_requirements 的卡，领取
            # 行为与今天完全一致」这条红线在协议层面被打破（旧 leader 的
            # `store_claim` 存根只认三个参数）。
            digest = ""
            if card_for_gate and machine_requirements_of(card_for_gate):
                digest = machine_digest_of(getattr(self, "cfg", None) or {})
            claim_kwargs = {"machine_digest": digest} if digest else {}
            if getattr(self, "_force_deps", False):
                claim_kwargs["force_deps"] = True
            for attempt in (1, 2):
                try:
                    out = store_claim(tid, self.name, minutes, **claim_kwargs)
                    log(f"{tid} store 领取成功（lease {out.get('claim', {}).get('lease_id', '')[:8]}）")
                    self.last_claim_error = None
                    self._confirm_store_lease(tid, out, minutes)
                    return True
                except HiveError as exc:
                    log(f"{tid} store 领取失败：{exc}")
                    self.last_claim_error = exc
                    # leader store 里没这张卡（启动后新增的卡没被摄入）：
                    # 用本机 Git 卡面补登记一次，然后重试领取。只重试这一轮，
                    # 不把「补登记」变成无限循环。
                    if (attempt == 1 and isinstance(exc, StoreCallError)
                            and exc.kind == "no_task"
                            and self._ingest_missing_card(tid)):
                        log(f"{tid} 已补登记进 leader store，重试领取")
                        continue
                    return False
            return False

        cfg = claim_backoff_config()
        info = self.h.claim_info(tid)
        holder = _claim_holder(info)
        if holder and holder != self.name:
            log(f"{tid} 已被 {holder} 领取，不重试")
            _cleanup_claim_artifacts(self.dir, tid)
            return False
        lease = int(self.h.card(tid).get("lease_minutes") or 180)
        claimed_at = iso()
        lease_until = iso(now() + timedelta(minutes=lease))
        # fencing token：每次领取生成唯一 lease_id，并把卡面 fence 推进一格。
        # 结果里带上它；旧 worker 的 lease_id 对不上当前 claim 时，写入直接被拒。
        card = self.h.card(tid)
        project = project_of(card)
        fence = Hive._fence_of(card) + 1
        lease_id = uuid.uuid4().hex
        payload = json.dumps({
            "task": tid, "agent": self.name,
            "claimed_at": claimed_at,
            "lease_until": lease_until,
            "lease_id": lease_id,
            "fence": fence,
            "backend": "git",
            **({"force_deps": True} if getattr(self, "_force_deps", False) else {}),
            "host": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", ""),
        }, ensure_ascii=False, indent=2)

        last_err: Exception | None = None
        succeeded = False
        refreshed = True
        holder = ""

        def _won() -> bool:
            """抢到锁后的收口：复核配置漂移 → 本地留底 → 广播租约。

            刻意写成闭包而不是塞进 `finally`：复核不通过要**返回 False**
            （这次领取作废），而在 `finally` 里 raise/return 会把调用方
            真正关心的异常盖掉，也让「失败清理」和「成功收口」混在一起。
            """
            if not self._post_claim_machine_recheck(tid):
                return False
            rec = json.loads(payload)
            self._lease[tid] = rec
            save_local_lease(tid, rec)
            cluster_publish_lease({
                "task": tid, "agent": self.name,
                "host": self.cfg.get("host") or current_host(),
                "claimed_at": claimed_at, "lease_until": lease_until,
                "lease_id": lease_id, "fence": fence,
            })
            return True

        try:
            for attempt in range(cfg["retries"] + 1):
                try:
                    commit_file_to_ref(self.dir, f"claims/{tid}.json", payload,
                                       branch_ref("claim", tid, project), "origin/main",
                                       f"claim {tid} by {self.name}")
                except HiveError as e:
                    last_err = e
                    if not _claim_error_is_retryable(e):
                        raise
                    # 先刷新引用再判断：本地 origin/claim/<tid> 可能还是旧快照。
                    # fetch 自己也可能超时/抖动，不能因此把已经决定的重试直接掐掉；
                    # 但 fetch 没成功时也别拿旧快照断言「卡有主」。
                    refreshed = True
                    try:
                        self.h.fetch()
                    except HiveError as fe:
                        if not _claim_error_is_retryable(fe):
                            raise
                        refreshed = False
                        log(f"{tid} 重试前 fetch 失败（继续退避）: {_claim_error_summary(fe)}")
                    info = self.h.claim_info(tid)
                    holder = _claim_holder(info)
                    if holder and refreshed:
                        if holder == self.name:
                            # push 报错但远端已经是我的 claim：上一次其实成功了
                            # （典型是响应丢了/超时后才落地），别再从头抢。
                            log(f"{tid} 领取成功（远端已有我的 claim）")
                            succeeded = True
                            return _won()
                        # 能确认有主：正常的竞争失败，不进退避。
                        raise HiveError(
                            f"{tid} 已被 {holder} 领取（抢锁失败，不重试；"
                            f"push: {_claim_error_summary(e)}）")
                    if holder and not refreshed:
                        log(f"{tid} 本地引用显示 {holder} 持有，但刷新失败，先不据此放弃")
                    if attempt >= cfg["retries"]:
                        break
                    delay = claim_backoff_delay(attempt + 1, cfg)
                    log(f"{tid} 领取失败（{_claim_error_summary(e)}），"
                        f"{delay:.2f}s 后重试（{attempt + 1}/{cfg['retries']}）")
                    _claim_sleep(delay)
                else:
                    log(f"{tid} 领取成功")
                    succeeded = True
                    return _won()
            # 次数用尽：把「谁拿了」写进错误里，别只报 push 失败。
            if refreshed and holder == self.name:
                succeeded = True
                return _won()
            if refreshed and holder:
                raise HiveError(
                    f"{tid} 领取失败：已重试 {cfg['retries']} 次仍未抢到，"
                    f"当前持有者 {holder}")
            if holder:
                raise HiveError(
                    f"{tid} 领取失败：已重试 {cfg['retries']} 次仍未成功，"
                    f"本地引用显示 {holder} 持有但刷新失败，无法确认；"
                    f"最后错误：{_claim_error_summary(last_err)}")
            raise HiveError(
                f"{tid} 领取失败：已重试 {cfg['retries']} 次仍未成功"
                f"（可能引用陈旧或网络不稳；最后错误：{_claim_error_summary(last_err)}）")
        finally:
            if not succeeded:
                # 中断（KeyboardInterrupt）或重试用尽：清掉本地可能留下的 claim
                # 半成品；远端失败 push 本身不会改任何引用。
                _cleanup_claim_artifacts(self.dir, tid)

    def _post_claim_machine_recheck(self, tid: str) -> bool:
        """push 成功后复核「本机声明还是预检时那一份吗」→ `True` 表示可以继续。

        为什么要这一步：预检是**锁前**的结论，而 push 可能带指数退避重试，
        中间隔几十秒。这段时间里 `agents/<name>.json` 被改（换 capabilities、
        改 machine 块）是真实发生过的配置漂移。此时租约已经在我们手上，
        必须主动吐回去，而不是等 store 的锁上复核或 watchdog 事后发现。

        做法（全部 best-effort，绝不把已成功的领取变成异常的一半）：
          1. 重读配置（`_reload_cfg`），重跑机器预检；
          2. 不通过 → 删远端 `claim/<tid>` 分支（只在自己还持有时）、
             清本地租约留底、往卡面写一条留痕；
          3. 返回 `False`，让调用方把这次领取判成失败（不会去建 worktree）。

        注意：**不改卡的 state**。机器不合格 ≠ 卡有问题，卡仍然 ready。
        """
        try:
            self._reload_cfg()
            card = self.h.card(tid)
        except Exception:  # noqa: BLE001 —— 复核本身失败不该把领取判死
            return True
        ok, reasons = machine_preflight(card, getattr(self, "cfg", None) or {})
        if ok:
            return True
        why = "；".join(reasons) or "本机不满足卡面机器条件"
        log(f"{tid} 领取后复核不通过（配置在预检与 push 之间变了），自动释放：{why}")
        try:
            info = self.h.claim_info(tid)
            if _claim_holder(info) == self.name:
                git_net(["push", "origin", f":refs/heads/claim/{tid}"],
                        self.dir, check=False)
                log(f"{tid} 已删除远端 claim 分支（自动释放）")
        except Exception as exc:  # noqa: BLE001
            log(f"{tid} 自动释放失败（留给 watchdog 回收）: {exc}")
        try:
            clear_local_lease(tid)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._note_machine_drift(tid, why)
        except Exception as exc:  # noqa: BLE001
            log(f"{tid} 卡面留痕失败（不影响释放）: {exc}")
        record_machine_skip(tid, reasons, agent=self.name)
        return False

    def _note_machine_drift(self, tid: str, why: str) -> None:
        """在卡面写一条「领取后复核不通过、已自动释放」的备注（只追加正文）。

        只改正文备注，**不动 state/owner**：卡回到 ready 等合格的机器，
        不是被判定为有问题。
        """
        card = self.h.card(tid)
        body = str(card.get("_body") or "")
        note = (f"\n\n---\n\n**机器条件复核（{iso()}，{self.name}）**："
                f"领取后复核发现本机声明与预检时不一致，已自动释放租约。"
                f"原因：{why}\n")
        self.h.save_card(card, body + note)
        self.h.commit_and_push(
            f"machine-recheck {tid}: release {self.name}",
            [f"tasks/{tid}.md"])

    # -- 租约心跳 ---------------------------------------------------------- #
    @contextmanager
    def lease_heartbeat(self, tid: str, release: bool = True):
        """任务运行期间周期性刷新 claim 的 lease_until。

        活着的 worker 自己续租，watchdog 才能放心把「租约过期」判成死亡
        （否则健康的长任务会被错杀）。best-effort：刷新失败只 log，不打断任务。

        `release=False` 给异步提交 job 用：续租只负责保命，结果写完由
        `finish_submit` 自己释放租约（T-0492，释放早了 store 会拒收结果）。
        """
        stop = threading.Event()
        # T-0423：续租口径与 claim 一致（卡面 → origin/main → 兜底）。否则本机
        # 卡面陈旧时，claim 拿到 300 分钟、第一次心跳又按 10 分钟续，任务照样被
        # 提前判死——两处必须是同一个取值函数。
        lease = (store_lease_minutes_for(getattr(self.h, "dir", None), tid,
                                         self.h.card(tid))
                 if claim_backend() == "store"
                 else int(self.h.card(tid).get("lease_minutes") or 180))
        interval = max(5, lease // 3) * 60  # 秒
        t = threading.Thread(target=self._heartbeat_loop, args=(tid, interval, stop),
                            name=f"hb-{tid}", daemon=True)
        t.start()
        # 状态推送比租约心跳快得多（默认 60s）：租约只用来判死活，进度要给看板看
        sp = threading.Thread(
            target=self._status_loop,
            args=(tid, status_push_interval(), stop), name=f"st-{tid}", daemon=True)
        sp.start()
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=5)
            sp.join(timeout=5)
            if not release:
                return
            # 任务已结束（成功/失败/异常都算），撤销租约
            if claim_backend() == "store":
                store_release(tid, self.name, requeue=True)
            else:
                cluster_release_lease(tid)

    def _heartbeat_loop(self, tid: str, interval: int, stop: threading.Event) -> None:
        while not stop.wait(interval):
            try:
                self._refresh_lease(tid)
            except Exception as e:  # noqa: BLE001  best-effort，绝不影响任务
                log(f"{tid} 心跳刷新失败（忽略）: {e}")

    def _refresh_lease(self, tid: str) -> None:
        """续租：把 claim 的 lease_until 往前推。父提交必须是当前 claim 分支才能快进。"""
        if claim_backend() == "store":
            info = self.h.claim_info(tid)
            if not isinstance(info, dict) or info.get("agent") != self.name:
                return
            try:
                store_lease(tid, self.name, str(info.get("lease_id") or ""),
                            store_lease_minutes_for(
                                getattr(self.h, "dir", None), tid,
                                self.h.card(tid)))
            except HiveError as exc:
                log(f"{tid} store 续租失败（忽略）: {exc}")
            return
        info = self.h.claim_info(tid)
        if not isinstance(info, dict) or not info.get("agent"):
            log(f"{tid} 租约已被回收（claim 分支不存在），停止续租")
            return
        if info.get("agent") != self.name:
            log(f"{tid} 租约已被 {info.get('agent')} 接管，停止续租")
            return
        lease = int(self.h.card(tid).get("lease_minutes") or 180)
        payload = dict(info)
        local = self._lease.get(tid) or load_local_lease(tid) or {}
        if not payload.get("lease_id"):
            payload["lease_id"] = local.get("lease_id") or uuid.uuid4().hex
        if payload.get("fence") is None:
            payload["fence"] = local.get("fence") or (Hive._fence_of(
                self.h.card(tid)) + 1)
        payload["lease_until"] = iso(now() + timedelta(minutes=lease))
        payload["refreshed_at"] = iso()
        self.h.fetch()
        project = self.h._project_for(tid)
        ref = branch_ref("claim", tid, project)
        commit_file_to_ref(
            self.h.dir, f"claims/{tid}.json",
            json.dumps(payload, ensure_ascii=False, indent=2),
            ref, f"origin/{ref}",
            f"lease {tid} by {self.name}")
        self._lease[tid] = payload
        save_local_lease(tid, payload)
        cluster_publish_lease({
            "task": tid, "agent": self.name,
            "host": info.get("host") or self.cfg.get("host") or current_host(),
            "claimed_at": info.get("claimed_at") or iso(),
            "lease_until": payload["lease_until"],
            "lease_id": payload.get("lease_id"),
            "fence": payload.get("fence"),
        })

    # -- 任务进度主动上报（agent -> hive）-------------------------------- #
    def set_status(self, tid: str, state: str = "", progress=None,
                   step: str = "", message: str = "") -> None:
        """里程碑：更新本机进度缓存并立刻推一次。"""
        cur = self._status.setdefault(tid, {})
        for k, v in (("state", state), ("progress", progress),
                     ("step", step), ("message", message)):
            if v not in (None, ""):
                cur[k] = v
        self.push_status(tid, milestone=True, **cur)

    def push_status(self, tid: str, milestone: bool = False, **fields) -> None:
        """上报进度：默认只走集群/HTTP，不再每个心跳 force push Git。

        同一张卡多次推送按字段合并（只覆盖本次给了的），所以心跳可以只刷新时间、
        里程碑只更新进度。best-effort：失败只 log，绝不打断正在跑的任务。

        是否写 Git 由 ``HIVE_STATUS_GIT`` 控制（见 :func:`status_git_mode`）：
        ``auto`` 只在里程碑且本机集群不可用时写一次，避免 Gitea 被 60s 进度刷爆。
        """
        mode = status_git_mode()
        write_git = mode == "always" or (
            mode == "auto" and milestone and not cluster_available())
        try:
            payload = {k: v for k, v in fields.items() if v is not None}
            payload["task"] = tid
            payload["agent"] = self.name
            payload["updated_at"] = iso()
            if write_git:
                try:
                    prev = self.h.status_info(tid)
                    merged = dict(prev) if isinstance(prev, dict) else {}
                    merged.update(payload)
                    payload = merged
                    project = self.h._project_for(tid)
                    ref = branch_ref("status", tid, project)
                    parent = (f"origin/{ref}"
                              if rev_parse(self.dir, f"origin/{ref}")
                              else "origin/main")
                    self.h.fetch()
                    commit_file_to_ref(
                        self.h.dir, f"status/{tid}.json",
                        json.dumps(payload, ensure_ascii=False, indent=2),
                        ref, parent,
                        f"status {tid} by {self.name}", force=True)
                except Exception as e:  # noqa: BLE001  写 Git 失败不影响集群通道
                    log(f"{tid} 状态写 Git 失败（继续推集群）: {e}")
            self._push_http(payload)
        except Exception as e:  # noqa: BLE001  best-effort，绝不影响任务本身
            log(f"{tid} 状态推送失败（忽略）: {e}")

    def _push_http(self, payload: dict) -> None:
        """进度主通道：先推 HIVE_PUSH_URL（老看板），再退到本机集群。

        跨机 agent 未必能访问看板主机，但**本机**集群一定在同一个 loopback 上；
        集群再把进度转给主节点并广播给其他机器。P0 起 Git 不再是进度主通道：
        两条都失败只影响看板，不再每 60s force push。
        """
        payload = dict(payload)
        payload.setdefault("updated_at", iso())
        payload.setdefault("agent", self.name)
        url = (os.environ.get("HIVE_PUSH_URL") or "").strip()
        if url:
            try:
                from urllib import request  # 延迟导入：没配 URL 时零开销
                req = request.Request(
                    url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST")
                request.urlopen(req, timeout=5).read()
                return
            except Exception as e:  # noqa: BLE001
                log(f"HTTP 状态推送失败（继续试本机集群）: {e}")
        if cluster_publish_progress(payload):
            return
        if url:
            log("HTTP 与集群状态推送都失败（忽略；进度只影响看板）")

    def _status_loop(self, tid: str, interval: int, stop: threading.Event) -> None:
        """周期上报：刷新 updated_at 并重推当前进度 —— 长时间没推就是失联信号。"""
        while not stop.wait(interval):
            try:
                self.push_status(tid, **self._status.get(tid, {}))
            except Exception:  # noqa: BLE001
                pass

    # -- 手工领取 / 提交（take / submit） ---------------------------------- #
    def prepare(self, tid: str) -> dict:
        """建 worktree + 写 task.md，不执行、不等待。供 `hive take` 使用。"""
        card = self.h.card(tid)
        repo_name = card.get("repo") or ""
        repo = local_repo_path(self.h, repo_name, self.cfg)

        git_net(["fetch", "--prune", "origin"], repo)
        wt_root = worktree_root(self.name, self.cfg, self.state)
        wt_root.mkdir(parents=True, exist_ok=True)
        wt = wt_root / tid
        if wt.exists():
            remove_worktree_dir(repo, wt)

        base = f"origin/{card.get('base') or 'main'}"
        if not card.get("fresh") and rev_parse(repo, f"origin/task/{tid}"):
            base = f"origin/task/{tid}"
        git(["worktree", "add", "-B", f"task/{tid}", str(wt), base], repo)

        ex = git(["rev-parse", "--git-path", "info/exclude"], wt).stdout.strip()
        ex_path = (wt / ex).resolve() if not os.path.isabs(ex) else Path(ex)
        try:
            old = ex_path.read_text(encoding="utf-8") if ex_path.exists() else ""
            if ".hive/" not in old:
                ex_path.write_text(old + "\n.hive/\n", encoding="utf-8")
        except OSError:
            pass

        (wt / ".hive").mkdir(exist_ok=True)
        prompt = PROMPT_HEADER.format(tid=tid) + self._render_card(card, wt)
        (wt / ".hive" / "task.md").write_text(prompt, encoding="utf-8")
        return {"card": card, "repo": repo, "wt": wt, "prompt": prompt,
                "summary_file": wt / ".hive" / "summary.md"}

    # -- 执行 -------------------------------------------------------------- #
    def run_tasks(self, tids, max_workers: int | None = None) -> dict:
        """并发跑多张**已领取**的卡：每张一个任务线程，各自独占自己的 worktree。

        * 并发上限取显式 `max_workers`，否则用 `self.max_workers`
          （构造时的 `--max-concurrency` 或 agent 配置，默认 1）。
        * 上限为 1 或只有一张卡时退化回串行 `run_task`，单卡路径与旧行为逐字一致
          （`hive take` / `hive work` 的单卡语义不变）。
        * 单任务线程崩溃/超时**只判本卡失败**，就地转成 failed 结果，不拖垮池里其他
          任务（错误隔离）；每张卡的日志本来就写各自的 `state/logs/<tid>.log`。
        * 返回 `{tid: result}`，与 `run_task` 的单卡结果同构，便于收集与断言。
        """
        tids = list(tids)
        if not tids:
            return {}
        if max_workers is None:
            max_workers = self.max_workers
        max_workers = max(1, int(max_workers))
        if len(tids) == 1 or max_workers == 1:
            # T-0204：串行路径也要错误隔离。旧代码是裸的
            # `{tid: self.run_task(tid) for tid in tids}`，一张卡抛异常会一路烧穿
            # 主循环、拖垮整台机器的 worker。这里逐张 try/except，单卡失败只判它自己。
            return {tid: self._run_task_isolated(tid) for tid in tids}

        results: dict[str, dict] = {}
        with ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix=f"hive-{self.name}") as pool:
            futures = {pool.submit(self.run_task, tid): tid for tid in tids}
            for fut in as_completed(futures):
                tid = futures[fut]
                try:
                    results[tid] = fut.result()
                except Exception as e:  # noqa: BLE001  错误隔离：只算本卡失败
                    log(f"{tid} 并发执行异常（不拖垮其他任务）: {e!r}")
                    try:
                        card = self.h.card(tid)
                    except Exception:  # noqa: BLE001  取不到卡也要能落一条失败
                        card = {}
                    results[tid] = self._fail(
                        tid, card, None, f"并发执行异常: {e!r}")
        return results

    def _run_task_isolated(self, tid: str) -> dict:
        """串行路径的单卡执行 + 错误隔离（T-0204）。

        任何异常只判这张卡失败，绝不向上抛——否则 `loop` 里一张状态不一致的卡
        （例如 worktree 被回收）就能让整台机器上的 worker 进程退出。
        """
        try:
            return self.run_task(tid)
        except Exception as e:  # noqa: BLE001  错误隔离：只算本卡失败
            log(f"{tid} 执行异常（不拖垮其他任务）: {e!r}")
            try:
                card = self.h.card(tid)
            except Exception:  # noqa: BLE001  取不到卡也要能落一条失败
                card = {}
            return self._fail(tid, card, None, f"执行异常: {e!r}")

    def run_task(self, tid: str) -> dict:
        card = self.h.card(tid)
        repo_name = card.get("repo") or ""
        try:
            repo = local_repo_path(self.h, repo_name, self.cfg)
        except HiveError as e:
            return self._fail(tid, card, None, str(e))

        started = iso()
        t0 = time.time()
        git_net(["fetch", "--prune", "origin"], repo)
        wt_root = worktree_root(self.name, self.cfg, self.state)
        wt_root.mkdir(parents=True, exist_ok=True)
        wt = wt_root / tid

        verify_only = self.mode == "verify"
        if verify_only and not (card.get("verify") or []):
            return self._fail(tid, card, None, "verify 模式的任务卡必须至少有一条 verify 命令")

        base = f"origin/{card.get('base') or 'main'}"
        branch = f"task/{tid}"
        if verify_only:
            branch = f"verify/{tid}"  # 只读检出，不产出代码分支
        elif not card.get("fresh") and rev_parse(repo, f"origin/task/{tid}"):
            base = f"origin/task/{tid}"  # 续跑上次的活；retry --fresh 时从 main 重来

        # T-0204：worktree 可能已被回收（gc / 手动清理），但卡仍是 assigned（有结果、
        # 还没 land）。resume 时**绝不**拿一个不存在的目录去 subprocess.run / 当 cwd，
        # 那会让 FileNotFoundError 一路烧穿整条 worker 流水线。这里统一：
        #   1) 目录还在就先卸掉（不管它还是不是合法 worktree）；
        #   2) 用 `git worktree add` 重建，拉到卡的 base；
        #   3) 重建后校验目录确实可用，否则把卡标 blocked 并写清原因，继续下一张。
        try:
            if wt.exists():
                remove_worktree_dir(repo, wt)
            git(["worktree", "add", "-B", branch, str(wt), base], repo)
        except HiveError as e:
            # T-0204：重建失败就把卡标 blocked 并写明原因，绝不整进程退出。
            reason = f"worktree 重建失败: {e}"
            self._block_card(tid, card, reason)
            return self._blocked_result(tid, card, reason)
        # 校验：worktree add 报成功但目录却不可用（磁盘满、路径被抢占、残留元数据），
        # 不能拿它当 cwd 去跑，否则还是 FileNotFoundError 整进程退出。git worktree
        # 的 .git 一定是个文件（指向主仓 .git/worktrees/<name>），缺失即不可用。
        if not (wt / ".git").exists():
            reason = f"worktree 重建后不可用（.git 缺失）: {wt}"
            self._block_card(tid, card, reason)
            return self._blocked_result(tid, card, reason)

        # .hive/ 只给 agent 和 worker 用，不进 git
        ex = git(["rev-parse", "--git-path", "info/exclude"], wt).stdout.strip()
        ex_path = (wt / ex).resolve() if not os.path.isabs(ex) else Path(ex)
        try:
            old = ex_path.read_text(encoding="utf-8") if ex_path.exists() else ""
            if ".hive/" not in old:
                ex_path.write_text(old + "\n.hive/\n", encoding="utf-8")
        except OSError:
            pass

        (wt / ".hive").mkdir(exist_ok=True)
        prompt = PROMPT_HEADER.format(tid=tid) + self._render_card(card, wt)
        (wt / ".hive" / "task.md").write_text(prompt, encoding="utf-8")
        summary_file = wt / ".hive" / "summary.md"

        logfile = self.state / "logs" / f"{tid}.log"
        out, timed_out, code = "", False, 0

        with self.lease_heartbeat(tid):
            self.set_status(tid, state="running", progress=5, step="启动",
                            message=("只跑验收，不调用 agent" if verify_only else
                                     ("等待人工完成" if self.manual else "agent 执行中")))
            if verify_only:
                log(f"{tid} 验证模式：只跑 verify，不调用 agent")
            elif self.manual:
                if os.name == "nt" and self.cfg.get("copy_prompt", True):
                    try:
                        subprocess.run("clip", input=prompt, text=True, shell=True,
                                       check=False, capture_output=True,
                                       **no_window_kwargs())
                        log("任务提示词已复制到剪贴板")
                    except OSError:
                        pass
                if self.launch:
                    cmdline = (self.launch.replace("{worktree}", str(wt))
                               .replace("{task}", tid)
                               .replace("{prompt}", str(wt / ".hive" / "task.md")))
                    try:
                        subprocess.Popen(cmdline, shell=True, cwd=str(wt))
                        log(f"已启动 GUI：{cmdline}")
                    except OSError as e:
                        log(f"启动 GUI 失败（继续手动）: {e}")
                log(f"{tid} 手动模式：请在 {wt} 里让 GUI agent 完成，然后写 {summary_file}")
                print(f"\n=== 任务 {tid} 已就绪 ===\n工作目录: {wt}\n任务卡:   {wt/'.hive'/'task.md'}"
                      f"\n完成后写: {summary_file}（或在此按 Ctrl-C 放弃）\n", flush=True)
                deadline = time.time() + int(card.get("timeout_minutes") or 120) * 60
                # T-0259：完成信号不再只有「人写 summary.md」一条路。
                # GUI agent 干完活忘了写 summary 是常态，旧逻辑会一路死等到
                # timeout 才判超时，把已经改完的卡判成失败（现场踩过）。
                # 现在三种信号任一成立即收工：
                #   1) summary.md 非空 —— 最明确，agent 自己写的自述；
                #   2) HEAD 变了      —— agent 自己 commit 过；
                #   3) 工作区有改动   —— 只改了文件没提交（worker 会兜底 commit）。
                # 2/3 只是「可以收工」的判据，**不放松任何质量闸门**：越界检查、
                # verify、结果闸门照旧全跑，判不过照样 failed。为了让「改到一半」
                # 不被误判，改动快照必须连续两次相同（间隔 settle 秒）才认。
                base = (rev_parse(wt, "HEAD") or "") + "\n" + "\n".join(changed_files(wt))
                settle = float(os.environ.get("HIVE_MANUAL_SETTLE_SECONDS") or 20)
                last_snap, last_change_at = base, 0.0
                while time.time() < deadline:
                    if summary_file.exists() and summary_file.stat().st_size > 0:
                        log(f"{tid} 手动模式：检测到 summary.md，收工")
                        break
                    snap = ((rev_parse(wt, "HEAD") or "") + "\n"
                            + "\n".join(changed_files(wt)))
                    if snap != base:
                        if snap != last_snap:
                            last_snap, last_change_at = snap, time.time()
                        elif time.time() - last_change_at >= settle:
                            log(f"{tid} 手动模式：改动已稳定 {int(settle)}s，收工")
                            break
                    time.sleep(5)
                else:
                    timed_out = True
            else:
                code, out, timed_out = self._exec(self.cmd, wt, prompt, logfile,
                                                  int(card.get("timeout_minutes") or 60) * 60, tid)

        # 越界检查：自举时代码仓和协调仓库是同一个，agent 能顺手改掉自己的任务卡
        # 交付口径 = 已提交（相对 base）+ 未提交的并集，防止「agent 自己 commit
        # 过后 changed_files 为空」既漏越界又误判零改动（T-0286）。
        changed: list[str] = (changed_files(wt) if verify_only
                              else [])
        oop: list[str] = []
        if not verify_only:
            # 基线对齐远端，免得把别人已 land 的文件算成本卡越界（T-0674）。
            scope = fetch_scope_base(wt, card.get("base") or "main")
            changed = delivery_files(wt, card.get("base") or "main")
            oop = out_of_paths(card.get("paths"), changed)
            if oop:
                real, upstream = split_scope(
                    oop, upstream_landed_files(wt, card.get("base") or "main"))
                if upstream:
                    log(f"{tid} 基线 {scope}：{len(upstream)} 个文件是上游已 land "
                        f"的产物，不计本卡越界：" + ", ".join(upstream[:8]))
                    oop = real
            if oop:
                log(f"{tid} 越界改动 {len(oop)} 个文件（paths 声明的是 "
                    f"{', '.join(card.get('paths') or []) or '未声明'}，基线 {scope}）："
                    f"{', '.join(oop[:8])}")

        # 提交 + push（agent 自己 commit 过也没关系）；验证模式不产出代码
        head = None
        blocked = oop and strict_paths(self.cfg)
        push_failed = False
        if blocked:
            log(f"{tid} 严格模式：有越界改动，不提交不验收，直接判失败")
        elif verify_only:
            head = rev_parse(wt, "HEAD")
        else:
            try:
                # stage 只加未提交的改动；已提交的已在 HEAD 里。
                stage_paths(wt, delivery_paths(card.get("paths"), changed_files(wt)),
                            card.get("paths"))
                if git(["diff", "--cached", "--quiet"], wt, check=False).returncode != 0:
                    git([*IDENT, "commit", "-m", f"hive({tid}): {card.get('title', '')}"], wt)
                head = rev_parse(wt, "HEAD")
                # 同 cmd_submit：把交付分支推到所有网络远端，别让
                # 「本机路径 origin」造成「结果 done 但主控 land 不了」。
                _, push_failures = push_task_branch(wt, tid, head)
                if push_failures:
                    log(f"{tid} 部分网络远端推送失败（结果闸门会核对）："
                        + " | ".join(push_failures))
            except HiveError as e:
                log(f"{tid} 推送代码分支失败: {e}")
                push_failed = True

        verify = []
        self.set_status(tid, state="verifying", progress=70, step="验收",
                        message=(f"越界改动，跳过验收" if blocked else
                                 f"{len(card.get('verify') or [])} 条验收命令"))
        if not blocked:
            for cmd in (card.get("verify") or []):
                p = run_verify(cmd, cwd=wt)
                verify.append(verify_entry(cmd, p))
                log(f"{tid} 验证 {p.returncode}: {cmd}")

        ok = (not blocked and code == 0 and not timed_out
              and all(v["code"] == 0 for v in verify))
        if blocked:
            error = "越界改动（严格模式）：" + ", ".join(oop[:8])
        elif push_failed:
            # T-0205：push 失败（本地有提交但没推）→ 判 failed，点名「未推送」
            ok = False
            error = "head 未推送：本地有提交但 task/<tid> 分支未推到远端"
        elif not ok:
            # 顺序很重要：verify 挂掉时 agent 的退出码往往是 0，
            # 写「agent 退出码 0」既误导人，也让 digest 的失败归因全跑偏
            bad = [str(v.get("cmd")) for v in verify if v.get("code")]
            if timed_out:
                error = "超时"
            elif bad:
                error = verify_failure_message(
                    verify, "verify 未通过: " + " | ".join(bad[:2]))
            else:
                error = f"agent 退出码 {code}"
        else:
            error = ""

        # 结果闸门（T-0205）：产结果前校验 head 在远端可获取、零改动非异常。
        # 只对「会产出代码分支」的 exec 路径生效；verify-only 不产出 task 分支，
        # 零改动是常态，绕开。blocked（越界严格）已经判失败，不再叠加。
        if not blocked and not verify_only and ok:
            # 零改动闸门只该拦「该改文件却没改」的卡；paths 为空即验收/台账卡，
            # 天然不产出文件改动（与 _FALLBACK_PATHS 的「验收卡，不改代码」同义），
            # 自动放行，否则「只打 tag / 只做验收」的卡在现版 hive 上永远判不绿。
            allow_empty = bool(card.get("allow_empty_diff")) or not (card.get("paths") or [])
            guard_ok, guard_err = guard_result_head(
                repo, tid, head, allow_empty, changed)
            if not guard_ok:
                ok = False
                error = guard_err
        if summary_file.exists() and summary_file.stat().st_size > 0:
            summary = summary_file.read_text(encoding="utf-8").strip()
        elif verify_only:
            summary = "verify-only 模式（无 agent 参与）\n" + "\n".join(
                f"$ {v['cmd']}  ->  {v['code']}\n" + "\n".join(v["tail"]) for v in verify)
        else:
            summary = "\n".join(out.strip().splitlines()[-30:])

        result = {
            "task": tid, "agent": self.name, "status": "done" if ok else "failed",
            "branch": branch, "base": card.get("base") or "main", "mode": self.mode,
            "head": head, "exit_code": code, "timed_out": timed_out,
            "started_at": started, "finished_at": iso(),
            "duration_s": round(time.time() - t0, 1),
            "verify": verify, "summary": summary, "error": error,
            "declared_paths": card.get("paths") or [],
            "changed_files": changed, "out_of_paths": oop,
        }
        annotate_result_failure(result)
        if self.open_pr and ok and not verify_only:
            result["pr"] = self.h.open_pr_for(tid, card, result, repo)
            log(f"{tid} PR: " + (result["pr"].get("url")
                                 or result["pr"].get("error") or "已处理"))
        # T-0296：store 写入失败不许静默 —— _write_result 把失败文本收在这里，
        # 下面让它出现在 result / 状态推送 / 日志三处。
        store_errors: list[str] = []
        self._write_result(tid, result, store_errors)
        if store_errors:
            # T-0296：Git 侧结果已落、store 侧没落。不许把它当成「干净完成」：
            # 结果里留可见标记（看板/digest 能看到），状态里也写明，日志再说一遍。
            result["store_write_error"] = store_errors[-1]
            self.set_status(tid, state=result["status"], progress=100,
                            step="完成（store 未写入）",
                            message=f"结果已写 Git，未写 leader store：{store_errors[-1]}")
        else:
            self.set_status(tid, state=result["status"], progress=100, step="完成",
                            message=(result.get("error") or result["status"]))

        if not self.keep:
            remove_worktree_dir(repo, wt)

        (self.state / "done" / tid).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        log(f"{tid} 完成: {result['status']}（{result['duration_s']}s）")
        return result

    def _render_card(self, card: dict, wt) -> str:
        lines = [f"- id: {card['id']}",
                 f"- 工作目录（宿主机和 chroot 内是同一个路径）: {wt}",
                 f"- 标题: {card.get('title', '')}",
                 f"- 仓库: {card.get('repo')}（基线 {card.get('base', 'main')}）",
                 f"- 允许修改: {', '.join(card.get('paths') or []) or '（未声明，尽量最小改动）'}"]
        if card.get("depends_on"):
            lines.append(f"- 依赖: {', '.join(card['depends_on'])}")
        if card.get("verify"):
            lines.append("- 验收命令（worker 会跑，必须全绿）:")
            lines += [f"    {c}" for c in card["verify"]]
        return "\n".join(lines) + "\n\n## 任务说明\n\n" + card.get("_body", "").strip() + "\n"

    def _exec(self, cmd: str, cwd: Path, prompt: str, logfile: Path, timeout_s: int, tid: str):
        env = os.environ.copy()
        env.update({
            "HIVE_TASK": tid, "HIVE_AGENT": self.name,
            "HIVE_PROMPT": str(cwd / ".hive" / "task.md"),
            "HIVE_WORKTREE": str(cwd),
        })
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        p = subprocess.Popen(
            cmd, shell=True, cwd=str(cwd), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env, **kwargs,
        )
        timed_out = False
        try:
            out, _ = p.communicate(prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                               capture_output=True, **no_window_kwargs())
            else:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            out, _ = p.communicate()
        logfile.write_text(out or "", encoding="utf-8")
        return p.returncode or 0, out or "", timed_out

    def _fail(self, tid: str, card: dict, wt, error: str) -> dict:
        result = {
            "task": tid, "agent": self.name, "status": "failed", "branch": f"task/{tid}",
            "base": card.get("base") or "main", "head": None, "exit_code": 1,
            "timed_out": False, "started_at": iso(), "finished_at": iso(),
            "duration_s": 0, "verify": [], "summary": error, "error": error,
        }
        try:
            self._write_result(tid, result)
        except LeaseFenced as exc:
            # 租约已被接管：这条失败结果也不许覆盖别人的结果，只在本地留痕。
            log(f"{tid} 失败结果被 fencing 拒绝（{exc}），不写远端")
            result["fenced"] = str(exc)
        (self.state / "done" / tid).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        log(f"{tid} 失败: {error}")
        return result

    def _block_card(self, tid: str, card: dict, reason: str) -> None:
        """把一张卡标 blocked 并写明原因（T-0204）。

        用于 worker 遇到**无法自行恢复**的卡（例如 worktree 重建失败）时，把卡推给
        人来处理，而不是让整条流水线停摆。best-effort：标失败只 log，绝不再抛，
        因为调用方还要继续处理下一张。
        """
        try:
            self.h.cmd_block(tid, reason=reason, who="worker")
        except Exception as e:  # noqa: BLE001  标不上也要能继续
            log(f"{tid} 标 blocked 失败（忽略，继续下一张）: {e}")

    def _blocked_result(self, tid: str, card: dict, reason: str) -> dict:
        """写一条 blocked 结果（看板/res 上有痕迹可查），返回该结果 dict。"""
        result = {
            "task": tid, "agent": self.name, "status": "blocked",
            "branch": f"task/{tid}", "base": card.get("base") or "main",
            "head": None, "exit_code": 1, "timed_out": False,
            "started_at": iso(), "finished_at": iso(), "duration_s": 0,
            "verify": [], "summary": reason, "error": reason,
        }
        try:
            self._write_result(tid, result)
        except Exception as e:  # noqa: BLE001
            log(f"{tid} 写 blocked 结果失败（忽略）: {e}")
        (self.state / "done" / tid).write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8")
        log(f"{tid} 已转 blocked: {reason}")
        return result

    def _write_result(self, tid: str, result: dict,
                      store_error: list | None = None) -> None:
        """写结果到 res/<tid>：先做租约 fencing，再 force-with-lease 推送。

        fencing 是纯 Git 模型缺的那道确定性防线：租约被回收/接管后，旧 worker
        即使进程还活着、手里还有 worktree，也不许把结果盖到新持有者头上。
        校验用**远端当前 claim** 与本地留底的 lease_id 对账，不匹配抛 LeaseFenced。

        T-0296：store 后端下结果还得写进 leader store，这一步失败**不许吞**。
        这里不改变 `_write_result` 的契约（LeaseFenced 仍然向上抛，调用方的
        失败/挂起路径不受影响），但把 store 写入的异常文本收进调用方给的
        `store_error` 列表，由 `run_task` 决定怎么让它变得可见。
        """
        lease = self._assert_lease(tid)
        for key in ("lease_id", "fence"):
            if result.get(key) in (None, "") and lease.get(key) not in (None, ""):
                result[key] = lease[key]
        project = self.h._project_for(tid)
        commit_file_to_ref(
            self.dir, f"results/{tid}.json",
            json.dumps(result, ensure_ascii=False, indent=2),
            branch_ref("res", tid, project), "origin/main",
            f"result {tid}: {result['status']} by {self.name}", force=True,
        )
        if lease.get("lease_id") or lease.get("fence") is not None:
            save_local_lease(tid, {**lease, "submitted_at": iso(),
                                   "result_status": result.get("status") or ""})
        elif result.get("lease") != "missing":
            result["lease"] = "missing"
        if claim_backend() == "store":
            claim = self.h.claim_info(tid) or {}
            written, note = record_store_result(
                self.h.dir, tid, self.name, str(claim.get("lease_id") or ""),
                result)
            if not written:
                # Git 侧已经落好（res/<tid> 在），只是 store 没写进去。
                # 交给调用方决定如何标记：绝不在这里静默吞掉。
                log(f"{tid} 结果已写入 res/{tid}，但 leader store 未写入：{note}")
                result["store_write_error"] = note
                if store_error is not None:
                    store_error.append(note)

    def _assert_lease(self, tid: str) -> dict:
        """确认「现在这个 claim 还是我的、且是我这一版租约」。

        返回远端 claim 的完整 payload（供结果落 lease_id/fence）。失败抛
        LeaseFenced —— 调用方必须把这次写入当成整条丢弃，而不是覆盖重试。
        """
        mine = self._lease.get(tid) or load_local_lease(tid) or {}
        if claim_backend() != "store":
            self.h.fetch()
        info = self.h.claim_info(tid)
        if not isinstance(info, dict) or not info.get("agent"):
            # claim 分支不存在有两种完全不同的情况：
            #   1) 我手里有这台机器的租约留底 → 说明**我**持有的租约被回收了，
            #      这正是「旧 worker 复活」，必须拒写（否则会覆盖新持有者）；
            #   2) 本就没 claim（总控 assign 后由 worker/人工直接跑）→ 旧行为允许，
            #      结果标 lease=missing 便于事后分辨，不算 fencing 失败。
            if str(mine.get("lease_id") or "") or mine.get("agent") == self.name:
                raise LeaseFenced(
                    f"{tid} 的 claim 分支已不存在（本机持有的租约被回收/关闭）")
            return {"lease": "missing", "task": tid}
        holder = str(info.get("agent") or "")
        if holder != self.name:
            raise LeaseFenced(f"{tid} 已被 {holder} 接管（本机 {self.name}）")
        my_id = str(mine.get("lease_id") or "")
        cur_id = str(info.get("lease_id") or "")
        if my_id and cur_id and my_id != cur_id:
            raise LeaseFenced(
                f"{tid} lease_id 不匹配（本地 {my_id[:8]} ≠ 远端 {cur_id[:8]}）")
        if my_id and not cur_id:
            raise LeaseFenced(f"{tid} 远端 claim 缺 lease_id，无法确认是本进程租约")
        return info

    # -- 主循环 ------------------------------------------------------------ #
    def loop(self, once=False, interval=30) -> None:
        log(f"worker {self.name} 启动（{self.dir}），轮询间隔 {interval}s")
        while True:
            try:
                # 常驻 worker 同时盯一下本机集群：进程挂了就重新拉起。
                # --no-cluster（定时/纯 git 领取）时整场都不碰集群服务。
                if not self.no_cluster:
                    cluster_ensure(self.dir)
                # 同 __init__：轮询也不能裸 reset，否则常驻 worker 每隔 interval 秒
                # 就把主工作区里未提交的改动抹一次。落后+脏时 sync_main 抛 HiveError，
                # 下面本来就 catch 住并继续下一轮，不会崩。
                self.h.sync_main()
                # T-0604：组内模式首次拉到一个空命名空间时，别把它当成 0 任务。
                # 只提示一次（Hive 实例记住已提示的项目），不阻断取活。
                self.h.warn_empty_project_fetch()
                pending = self.pending()
                # T-0601：**锁前**预检。必须早于 claim —— claim 是一次 push，
                # 一旦成功就已经归属，之后再 release 也收不回 fetch/checkout 的
                # 代价。不合格的卡在这里就被剔出本轮，`work --once` 与常驻循环
                # 共用这一个入口，不许另写一份。
                pending = self.preflight_pending(pending)
                claimed: list[str] = []
                for tid, _card in pending:
                    # T-0204：单张卡 claim 的意外（配置损坏、claim 锁逻辑抛非 HiveError）
                    # 只跳过这一张，绝不拖垮本轮其它卡，更不烧穿主循环。
                    try:
                        if self.claim(tid):
                            claimed.append(tid)
                    except Exception as e:  # noqa: BLE001
                        log(f"{tid} 领取异常（跳过本张，继续下一张）: {e!r}")
                if claimed:
                    # 一轮里可领的卡一次性丢进池子，按 max_concurrency 并发跑；
                    # 上限为 1 时 run_tasks 退化回逐张串行，行为与旧循环一致。
                    # T-0204：run_tasks 内部已对单卡做错误隔离，单卡异常只判它自己。
                    self.run_tasks(claimed)
                if once:
                    if not pending:
                        log("没有待办任务")
                    return
            except KeyboardInterrupt:
                log("收到中断，退出")
                return
            except HiveError as e:
                log(f"循环出错（继续）: {e}")
            except Exception as e:  # noqa: BLE001  T-0204：单卡意外绝不整进程退出
                log(f"循环异常（继续，不停掉流水线）: {e!r}")
            time.sleep(interval)

    def preflight_pending(self, pending) -> list[tuple[str, dict]]:
        """把本机不满足机器硬条件的卡剔出去（T-0601，锁前）。

        逐张调 `machine_preflight`（纯读，零副作用），不合格的写一条
        `~/.hive/skip.jsonl` 并打日志，然后从本轮待领列表里去掉。

        红线：**只**跳过领取，绝不动卡的状态。机器不合格 ≠ 卡有问题 ——
        卡仍然 ready，别的合格机器照常能领，`task list` 上它也只是对这台机器
        `machine_ok=false`。

        `HIVE_MACHINE_PREFLIGHT=0` 时 `machine_preflight` 恒返回 True，
        这里退化成原样返回（排障用：只保留总控过滤）。
        """
        if not pending:
            return pending
        agent = self.cfg or {}
        out: list[tuple[str, dict]] = []
        for tid, card in pending:
            # T-0604：项目闸门与机器预检同级，都是「锁前纯读」。顺序上先判
            # 项目，别组卡不必再跑机器条件匹配。
            if self._project_skip(tid, card):
                continue
            # T-1378：Discovery 签字门禁同层（锁前纯读）；未签字 FDE 卡跳过。
            if self._fde_skip(tid, card):
                continue
            ok, reasons = machine_preflight(card, agent)
            if ok:
                out.append((tid, card))
                continue
            why = "；".join(reasons) or "本机不满足卡面机器条件"
            log(f"{tid} 机器条件不满足，跳过领取（不 push claim、不建 worktree）：{why}")
            record_machine_skip(tid, reasons, agent=self.name)
        return out


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def cmd_init(args) -> None:
    d = Path(args.dir).expanduser().resolve()
    if getattr(args, "fresh", False):
        try:
            import hive_init
        except ImportError as exc:
            raise HiveError("找不到 hive_init.py（init --fresh 需要它和 hive.py 同目录）") from exc
        rc = hive_init.fresh_init(d, version=VERSION,
                                  dry_run=bool(getattr(args, "dry_run", False)),
                                  force=bool(getattr(args, "force", False)))
        if rc:
            sys.exit(rc)
        return
    d.mkdir(parents=True, exist_ok=True)
    if not (d / ".git").exists():
        git(["init", "-b", "main"], d)
    for sub in ("tasks", "inbox", "results", "agents"):
        (d / sub).mkdir(exist_ok=True)
        (d / sub / ".gitkeep").touch()
    # 工具随仓库走：每台机器 clone 下来就能 python3 hive.py
    # 伴侣模块（集群、冲突判定、派发渲染）有就一起带上；缺了也不影响主流程。
    here = Path(__file__).resolve().parent
    for name in ("hive.py", "hive_ports.py", "hive_cluster.py",
                 "hive_pr.py", "hive_compat.py", "conflict.py", "dispatch_prompt.py",
                 # T-0600：机器条件解析随仓库走，否则新协调仓的 task list /
                 # prompt 会静默看不到 machine_requirements（缺文件不报错，只是没段）
                 "hive_machine.py",
                 # T-1606/T-1609：干净初始化与工作区身份/体检随仓库走
                 "hive_init.py", "hive_workspace.py"):
        src = here / name
        dst = d / name
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            if name.endswith(".py"):
                os.chmod(dst, 0o755)
    readme = d / "README.md"
    if not readme.exists():
        readme.write_text(
            "# Hive 协同仓库\n\n"
            "这个仓库是任务总线，不放代码。\n\n"
            "- `tasks/T-*.md`：任务卡（总控写）\n"
            "- `inbox/<agent>/`：分派信号（总控写）\n"
            "- `results/T-*.json`：结果（worker 写，在 `res/<task>` 分支）\n"
            "- `claims/<task>.json`：租约（worker 写，在 `claim/<task>` 分支）\n"
            "- `agents/<agent>.json`：机器/agent 配置\n\n"
            "看板：`python3 hive.py status`\n",
            encoding="utf-8",
        )
    gi = d / ".gitignore"
    if not gi.exists():
        gi.write_text("*.log\n.hive/\n__pycache__/\n", encoding="utf-8")
    git(["add", "-A"], d)
    if git(["diff", "--cached", "--quiet"], d, check=False).returncode != 0:
        git([*IDENT, "commit", "-m", "hive: init"], d)
    if args.remote:
        if not git_ok(["remote", "get-url", "origin"], d):
            git(["remote", "add", "origin", args.remote], d)
        git_net(["push", "-u", "origin", "main"], d)
    log(f"协调仓库就绪: {d}")
    # 集群从「可选」提升为「默认推荐」：init 显式 --cluster 就顺手拉起。
    # worker 侧则默认拉起（hive work 可 --no-cluster 关），这样多机协作的
    # 最终一致性窗口从分钟级（等下一次 git push）降到秒级。
    if getattr(args, "cluster", False):
        if cluster_ensure(d):
            log("本机集群已拉起（hive cluster status 看主节点/在线节点）")
        else:
            log("集群没起来（缺 hive_cluster.py 或被 HIVE_CLUSTER_AUTOSTART=0 关掉）；"
                "不影响 init 结果")


DEFAULT_CLONE_REMOTE = "https://github.com/skywalk163/hive.git"


def _cleanup_clone_fresh_dest(dest: Path, existed_before: bool) -> None:
    """clone-fresh 失败清理：只清理本次命令自己创建的目标内容。"""
    try:
        if not dest.exists():
            return
        if existed_before:
            for child in list(dest.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    try:
                        child.unlink()
                    except OSError:
                        pass
        else:
            shutil.rmtree(dest, ignore_errors=True)
    except OSError:
        pass


def cmd_clone_fresh(args) -> int:
    """T-1614：hive.py clone-fresh <dest> 克隆系统并自动 fresh 初始化。

    不自动 push、不读 token；目标目录非空直接拒绝；失败清理本次克隆内容并给出恢复提示。
    """
    dest = Path(args.dest).expanduser().resolve()
    remote = getattr(args, "remote", None) or DEFAULT_CLONE_REMOTE
    branch = getattr(args, "branch", "main") or "main"
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    if dest.exists():
        if not dest.is_dir():
            raise HiveError(f"目标路径已存在且不是目录: {dest}")
        if any(dest.iterdir()):
            raise HiveError(f"目标目录非空，拒绝覆盖: {dest}（请换一个空目录）")
    next_steps = [
        f"cd {dest}",
        "python3 hive.py --dir . workspace status",
        "python3 hive.py --dir . doctor",
        "python3 hive.py --dir . status --json",
    ]
    steps = [
        f"git clone --branch {branch} {remote} {dest}",
        f"hive.py --dir {dest} init --fresh --force",
        f"写入 .hive/workspace.json (kind=seed)",
    ]
    if dry_run:
        payload = {"ok": True, "dry_run": True, "dest": str(dest),
                   "remote": remote, "branch": branch,
                   "steps": steps, "next_steps": next_steps}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"[clone-fresh][dry-run] 将执行：")
            for st in steps:
                print(f"  - {st}")
            print("下一步命令：")
            for st in next_steps:
                print(f"  {st}")
        return 0

    existed_before = dest.exists()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["git", "clone", "--branch", branch, remote, str(dest)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            tail = ((r.stderr or r.stdout or "").strip().splitlines() or [""])[-1]
            _cleanup_clone_fresh_dest(dest, existed_before)
            raise HiveError(
                f"git clone 失败（远端不可达 / 分支不存在？）: {tail[:300]}；"
                f"已清理目标目录，请检查 --remote/--branch 后重试")
        hv = dest / "hive.py"
        if not hv.is_file():
            _cleanup_clone_fresh_dest(dest, existed_before)
            raise HiveError(f"clone 结果缺少 hive.py: {hv}（分支不对？）；已清理目标目录")
        ir = subprocess.run(
            [sys.executable, str(hv), "--dir", str(dest), "init", "--fresh", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if ir.returncode != 0:
            tail = ((ir.stderr or ir.stdout or "").strip().splitlines() or [""])[-1]
            _cleanup_clone_fresh_dest(dest, existed_before)
            raise HiveError(
                f"clone 后 init --fresh 失败（rc={ir.returncode}）: {tail[:300]}；"
                f"已清理目标目录，可手动重试: python3 hive.py --dir <dest> init --fresh --force")
        marker = None
        status = None
        if hive_workspace is not None:
            marker = hive_workspace.write_marker(dest, "seed", VERSION)
            status = hive_workspace.detect(dest)
        else:
            mp = dest / ".hive" / "workspace.json"
            if not mp.is_file():
                mp.parent.mkdir(parents=True, exist_ok=True)
                marker = {"schema": "hive.workspace/v1", "kind": "seed",
                          "version": VERSION}
                mp.write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
            else:
                try:
                    marker = json.loads(mp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    marker = {"schema": "hive.workspace/v1", "kind": "seed",
                              "version": VERSION}
        payload = {"ok": True, "dry_run": False, "dest": str(dest),
                   "remote": remote, "branch": branch, "marker": marker,
                   "status": status, "next_steps": next_steps}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"已干净克隆并初始化: {dest} (branch={branch}, kind=seed)")
            print("验证命令：")
            for st in next_steps:
                print(f"  {st}")
        return 0
    except HiveError:
        raise
    except Exception as exc:  # noqa: BLE001
        _cleanup_clone_fresh_dest(dest, existed_before)
        raise HiveError(f"clone-fresh 失败，已清理目标目录: {exc}") from exc


def cmd_agent(args) -> None:
    if args.action in ("enroll", "revoke"):
        import mcp_auth
        if not args.name:
            raise HiveError(f"agent {args.action} 需要 --name")
        if args.action == "revoke":
            n = mcp_auth.revoke(args.name)
            log(f"已吊销 {args.name} 的 {n} 个 MCP token")
            return
        token = mcp_auth.enroll(args.name, getattr(args, "role", "worker") or "worker")
        cfg = mcp_auth.config_snippet(token)
        print(f"agent: {args.name}")
        print(f"token: {token}")
        print("MCP 配置（写到该 agent 的客户端配置里）：")
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return
    h = Hive(args.dir)
    if args.action == "list":
        for p in sorted((h.dir / "agents").glob("*.json")):
            cfg = json.loads(p.read_text(encoding="utf-8"))
            print(f"{cfg.get('name'):<16} host={cfg.get('host') or '-':<8} "
                  f"abilities={cfg.get('abilities', [])} "
                  f"caps={cfg.get('capabilities', [])} "
                  f"{'manual' if cfg.get('manual') else cfg.get('command', '')[:60]}"
                  f"{'  [接单]' if cfg.get('mode') == 'accept' else ''}"
                  f"{'  [可派]' if cfg.get('dispatchable') else ''}")
        return
    if args.action == "show":
        # T-0601：`hive agent show <name>` —— 除了配置本身，最有用的是
        # 「本机不可领的卡」清单：机器声明写错了（少写 gpu / os 拼错），
        # 现象只是「这台机器永远接不到某些卡」，从别处根本看不出来。
        if not args.name:
            raise HiveError("agent show 需要 --name")
        cfg = h.agent(args.name)
        # T-0604：所属项目 / 每项目可见卡数 / 上次组内 fetch 时间。
        projects = agent_projects(cfg)
        cards = h.cards()
        project_cards = {p: sum(1 for c in cards.values() if project_of(c) == p)
                         for p in projects}
        last_fetch = last_scoped_fetch_of(h.dir, args.name)
        if getattr(args, "json", False):
            rows = []
            for tid, c in sorted(cards.items()):
                req = machine_requirements_of(c)
                if not req:
                    continue
                ok, reasons = machine_status_of(c, cfg)
                rows.append({"id": tid, "state": c.get("state") or "",
                             "repo": c.get("repo") or "",
                             "machine": req, "machine_text": machine_text_of(c),
                             "machine_ok": ok, "machine_reasons": reasons})
            print(json.dumps({
                "agent": args.name,
                "config": cfg,
                "projects": projects,
                "project_cards": project_cards,
                "last_scoped_fetch": last_fetch,
                "machine_digest": machine_digest_of(cfg),
                "machine_cards": rows,
                "machine_blocked": [r for r in rows if not r["machine_ok"]],
            }, ensure_ascii=False, indent=2))
            return
        print(f"agent: {args.name}")
        for key in ("host", "mode", "abilities", "capabilities", "repos",
                    "worktrees", "max_concurrency", "dispatchable"):
            if key in cfg:
                print(f"  {key:<16} {cfg.get(key)}")
        print(f"  projects         {projects}")
        print(f"  上次组内 fetch    {last_fetch or '（从未）'}")
        print("  项目可见卡:")
        for project in projects:
            print(f"    {project:<16} {project_cards[project]} 张")
        print(f"  machine_digest   {machine_digest_of(cfg) or '（不可算）'}")
        if isinstance(cfg.get("machine"), dict):
            print(f"  machine          {cfg['machine']}")
        blocked = []
        for tid, c in sorted(cards.items()):
            if not machine_requirements_of(c):
                continue
            ok, reasons = machine_status_of(c, cfg)
            if not ok:
                blocked.append((tid, c, reasons))
        if not blocked:
            print("\n本机不可领的卡：（无 —— 所有带机器条件的卡这台机器都能领）")
        else:
            print(f"\n本机不可领的卡（{len(blocked)} 张，卡本身没问题，只是这台机器不合格）：")
            for tid, c, reasons in blocked:
                print(f"  {tid}  {c.get('state') or '':<8} {c.get('title') or ''}")
                print(f"      卡面要求：{machine_text_of(c) or '（原文见卡）'}")
                for why in reasons:
                    print(f"      ✗ {why}")
        return
    if not args.name:
        raise HiveError("agent add 需要 --name")
    repos = {}
    for item in args.repo or []:
        if "=" not in item:
            raise HiveError(f"--repo 需要 name=path 形式: {item}")
        k, v = item.split("=", 1)
        repos[k] = v
    mode = args.mode or ("manual" if args.manual else "exec")
    # T-0259：重新登记时没传 --dispatchable 视为「保持原状」。
    # 否则一次手滑（或脚本里复制粘贴旧命令）就把某台机器的自动分派悄悄关掉，
    # 而现象只是「这台机器再也不接卡了」，很难查到是登记时被冲掉的。
    p_old = h.dir / "agents" / f"{args.name}.json"
    old_cfg: dict = {}
    if p_old.exists():
        try:
            old_cfg = json.loads(p_old.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            old_cfg = {}
    dispatchable = bool(getattr(args, "dispatchable", False))
    if not dispatchable and old_cfg:
        dispatchable = bool(old_cfg.get("dispatchable"))
    # T-0604：--projects 接受逗号分隔（可多值）；重复登记不传时沿用旧绑定，
    # 免得改个 command 就把这台机器悄悄打回 default（与 dispatchable 同款坑）。
    raw_projects = getattr(args, "projects", None)
    projects = (normalize_projects(raw_projects, strict=True) if raw_projects
                else agent_projects(old_cfg))
    cfg = {
        "name": args.name,
        "host": (args.host or current_host()).strip().lower(),
        "command": args.command or "",
        "mode": mode,
        "manual": mode == "manual",
        "abilities": args.abilities or [],
        "capabilities": args.capabilities or [],
        "projects": projects,
        "repos": repos,
        "launch": args.launch or "",
        "worktrees": args.worktrees or "",
        "max_concurrency": args.max_concurrency or 1,
        "created": iso(),
    }
    # accept 模式的接单窗口是长期配置，`agent add` 会重建整份 json，
    # 不显式继承就会被一次重新登记冲掉（与 dispatchable 同款坑）。
    accept_window = getattr(args, "accept_window_minutes", None)
    if accept_window is None and p_old.exists():
        try:
            accept_window = json.loads(p_old.read_text(encoding="utf-8")).get(
                "accept_window_minutes")
        except (OSError, ValueError):
            accept_window = None
    if mode == "accept":
        try:
            cfg["accept_window_minutes"] = (
                int(accept_window) if accept_window not in (None, "")
                else DEFAULT_ACCEPT_WINDOW_MINUTES)
        except (TypeError, ValueError):
            cfg["accept_window_minutes"] = DEFAULT_ACCEPT_WINDOW_MINUTES
    if dispatchable:
        cfg["dispatchable"] = True
    p = h.dir / "agents" / f"{args.name}.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    h.commit_and_push(f"agent: register {args.name}",
                      [f"agents/{args.name}.json"])
    log(f"已登记 {args.name}")


def cmd_repo(args) -> None:
    """本机代码仓路径：查看、扫描、记忆，以及主控替别的机器代记。"""
    h = Hive(args.dir)
    if hive_repos is None:
        raise HiveError("缺少 hive_repos.py：把它拷到 hive.py 同目录再试")
    store = hive_repos.BindingStore(host=current_host())
    action = args.action

    if action == "list":
        res = h.resolve_repos()
        roots = hive_repos.default_roots(h.dir, h._repo_extra_roots())
        if args.json:
            print(json.dumps({
                "host": current_host(),
                "workspace": [str(p) for p in roots],
                "repos": res,
            }, ensure_ascii=False, indent=2))
            return
        print(f"本机 {current_host()}，工作区："
              f"{'，'.join(str(p) for p in roots) or '（无）'}")
        if not res:
            print("  （没有任何登记/记忆的代码仓）")
        for name in sorted(res):
            r = res[name]
            if r.get("status") == "ok":
                mark = "✓" if r.get("verified") else "?"
                print(f"  {mark} {name:<14} {r['path']}  [{r.get('source')}]")
            else:
                print(f"  ✗ {name:<14} {r.get('status')}"
                      f"（{len(r.get('candidates') or [])} 个候选）")
            for n in r.get("notes") or []:
                print(f"      - {n}")
            if r.get("status") != "ok":
                cands = r.get("candidates") or []
                for c in cands[:8]:
                    print(f"      候选: {c['path']} [{c.get('kind')}]")
                if len(cands) > 8:
                    print(f"      … 另有 {len(cands) - 8} 个候选")
        print("✓ = remote 强匹配；? = 目录名/显式指定（没 remote 佐证）")
        return

    if action == "scan":
        roots = hive_repos.default_roots(h.dir, h._repo_extra_roots())
        index = hive_repos.scan_repos(roots)
        if getattr(args, "name", None):
            index = [c for c in index
                     if hive_repos.matches_name(args.name, c["path"], c["remote"])]
        if args.json:
            print(json.dumps({
                "workspace": [str(p) for p in roots],
                "repos": [{"path": str(c["path"]), "remote": c.get("remote") or "",
                           "depth": c.get("depth", 0)} for c in index],
            }, ensure_ascii=False, indent=2))
            return
        print("工作区：" + ("，".join(str(p) for p in roots) or "（无）"))
        for c in sorted(index, key=lambda x: (x["root"], x["depth"], str(x["path"]))):
            print(f"  {c['path']}  remote={c.get('remote') or '-'}")
        if not index:
            print("  （没发现 git 仓；用 HIVE_WORKSPACE 指到你的工作目录再试）")
        return

    if action == "bind":
        name, raw = getattr(args, "name", None), getattr(args, "path", None)
        if not name or not raw:
            raise HiveError("hive repo bind 需要 <name> <path>")
        p = Path(raw).expanduser()
        if not p.exists():
            raise HiveError(f"路径不存在: {p}")
        if not hive_repos.is_git_repo(p):
            raise HiveError(f"不是 git 仓（目录里没有 .git）: {p}")
        remote = hive_repos.remote_url(p)
        kind = hive_repos.matches_name(name, p, remote)
        entry = store.set(name, p, remote=remote, source="user")
        h._repo_resolution = None
        print(f"已记住：{name} -> {entry['path']}（host={store.host}）")
        if kind != "remote":
            print(f"注意：remote={remote or '无'} 与仓名 {name} 对不上，"
                  "仍按你给的路径使用；确认没选错仓。", file=sys.stderr)
        return

    if action == "unbind":
        name = getattr(args, "name", None)
        if not name:
            raise HiveError("hive repo unbind 需要 <name>")
        ok = store.remove(name)
        h._repo_resolution = None
        print(f"已删除本机记忆：{name}" if ok else f"本机记忆里没有 {name}")
        return

    if action == "remember":
        host = (getattr(args, "host", None) or "").strip().lower()
        if not host:
            raise HiveError("hive repo remember 需要 --host <机器名>")
        pairs = getattr(args, "repo", None) or []
        if not pairs:
            raise HiveError("hive repo remember 需要至少一个 --repo name=path")
        p = h.dir / "repo-paths.json"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        hosts = data.setdefault("hosts", {})
        if not isinstance(hosts, dict):
            hosts = {}
            data["hosts"] = hosts
        sec = hosts.setdefault(host, {})
        if not isinstance(sec, dict):
            sec = {}
            hosts[host] = sec
        for item in pairs:
            if "=" not in item:
                raise HiveError(f"--repo 需要 name=path 形式: {item}")
            name, val = item.split("=", 1)
            name, val = name.strip(), val.strip()
            if not name or not val:
                raise HiveError(f"--repo 需要 name=path 形式: {item}")
            sec[name] = {"path": val, "updated": iso(),
                         "by": "controller"}
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                     encoding="utf-8")
        h.commit_and_push(f"repo: remember {host} paths", ["repo-paths.json"])
        print(f"已写入 repo-paths.json：{host} → "
              + ", ".join(f"{k}={v['path']}" for k, v in sorted(sec.items())))
        return

    raise HiveError(f"未知 repo 动作: {action}")


_VERIFY_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
_VERIFY_PROSE_VERBS = (
    "启动", "确认", "检查", "跑一遍", "验证", "确保", "观察", "等待",
    "看一眼", "看下", "统计", "测量", "复现", "比对一下",
)
_VERIFY_ASSERT_WORDS = (
    "实例数为0", "实例数为 0", "实例数=0", "不变", "除外", "为0", "为 0",
    "至少", "均为", "等于0", "等于 0", "不应", "必须",
)


def lint_verify_command(cmd: str) -> str:
    """`verify` 里一条命令的静态体检；合法返回空串，不合法返回人话原因（T-0801）。

    原则：verify 只放**可执行命令**，口径说明写进 body。两道闸：
    1. 中文/全角字符 —— 说明混进命令（shell 会把中文当命令名，argparse 会当多余参数）；
    2. 以「启动/确认/检查/跑一遍…」开头，或含「不变/为0/至少…」这类断言口吻。
    """
    text = str(cmd or "").strip()
    if not text:
        return "空命令"
    m = _VERIFY_CJK_RE.search(text)
    if m:
        snippet = text[max(0, m.start() - 12):m.start() + 14]
        return (f"混入中文/全角字符（“…{snippet}…”）：verify 只放可执行命令，"
                f"口径说明请写进 body")
    head = text
    while re.match(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+", head):
        head = head.split(None, 1)[1]
    first = (head.split() or [""])[0]
    for verb in _VERIFY_PROSE_VERBS:
        if first.startswith(verb):
            return (f"以描述性动词 {first!r} 开头，不是可执行程序"
                    f"（想描述口径就写进 body）")
    for word in _VERIFY_ASSERT_WORDS:
        if word in text:
            return (f"含断言口吻 {word!r}；verify 只放命令，"
                    f"“成立/不成立”的说明属于 body")
    return ""


def verify_lint_suggestion(cmd: str) -> str:
    """给坏命令一条可直接粘贴的合法形式（取第一个中文前的命令前缀）。"""
    text = str(cmd or "").strip()
    prefix = _VERIFY_CJK_RE.split(text, 1)[0].strip()
    # 中文说明前面常留一个裸数字（「60秒内」的 60），它不是命令参数，去掉。
    prefix = re.sub(r"(\s+\d+)+$", "", prefix).strip()
    if prefix and lint_verify_command(prefix) == "":
        return prefix
    return "python3 -m pytest -q tests/test_xxx.py"


def lint_verify_commands(commands, prose: bool = False) -> list[tuple[str, str]]:
    """批量体检；`prose=True`（--verify-prose）时全部放行（T-0801）。"""
    if prose:
        return []
    bad: list[tuple[str, str]] = []
    for cmd in (commands or []):
        reason = lint_verify_command(cmd)
        if reason:
            bad.append((str(cmd), reason))
    return bad


_NEEDS_SPLIT_RE = re.compile(r"[,，、;；\s]+")


def needs_vocabulary(agents: dict) -> set[str]:
    """所有 agent 声明的能力词并集（abilities 与 capabilities 都算）。"""
    vocab: set[str] = set()
    for a in (agents or {}).values():
        vocab |= {str(x).lower() for x in (a.get("abilities") or [])}
        vocab |= {str(x).lower() for x in (a.get("capabilities") or [])}
    return vocab


def lint_needs(needs, vocab: set[str], allow_unknown: bool = False):
    """`task new` 的 needs 体检（T-0803）。

    返回 (clean_needs, unknown)。复合词（`code,verify` / `python pytest`）永远
    非法——以前它会被当成一个词，整张卡再也派不出去；未知词默认拒绝，
    `--allow-unknown-needs` 放行并交给调用方在卡面留 `unknown_needs` 标记。
    """
    clean: list[str] = []
    unknown: list[str] = []
    for raw in (needs or []):
        tag = str(raw).strip().lower()
        if not tag:
            continue
        if _NEEDS_SPLIT_RE.search(tag):
            parts = [x for x in _NEEDS_SPLIT_RE.split(tag) if x]
            raise HiveError(
                f"needs 里的 {raw!r} 是复合词（逗号/空格/顿号分隔）："
                f"请拆成多项 {parts!r}；一项只放一个能力词（T-0803）")
        if tag not in clean:
            clean.append(tag)
        if vocab and tag not in vocab and tag not in unknown:
            unknown.append(tag)
    if unknown and not allow_unknown:
        known = " ".join(sorted(vocab))
        raise HiveError(
            f"needs 里有当前没有任何 agent 声明的词：{', '.join(unknown)}\n"
            f"  当前词表（{len(vocab)} 个）：{known}\n"
            f"  后果：这条 needs 会把卡永久挡在派发之外，报错只会说「能力缺失」。\n"
            f"  修法：改成词表里的词；确需保留请加 --allow-unknown-needs"
            f"（卡面会写 unknown_needs，体检/看板能识别）")
    return clean, unknown


def cmd_task(args) -> None:
    h = Hive(args.dir)
    if args.action == "list":
        # T-0435：卡面之外还要看 `res/<tid>` —— submit 只推结果分支、不改卡面，
        # 只读卡面就会把「已交付待合入」显示成 assigned（主控因此误判过三回）。
        # 批量读与 cmd_status 同源：一次 cat-file 读回，缺失的退回逐个 git show。
        cards = h.cards()
        projects = {check_project_slug(p) for p in (getattr(args, "project", None) or [])}
        if projects:
            cards = {tid: c for tid, c in cards.items()
                     if project_of(c) in projects}
        # T-0601：`machine_ok` 是「对**当前 agent** 的可领性」。默认取
        # $HIVE_AGENT（agent 自己的 shell 里就有），也可以用 --agent 显式指定；
        # 两者都没有时该字段为 None（「不适用」），老输出逐字节不变。
        who = (getattr(args, "agent", None) or os.environ.get("HIVE_AGENT") or "").strip()
        who_cfg = agent_cfg_or_empty(h, who) if who else None
        rows = []
        for tid, c in cards.items():
            res = h.result_info(tid)
            rows.append(h.task_row(tid, c, res=res, claim=h.claim_info(tid),
                                   agent=who_cfg))
        wanted = {str(s).strip().lower() for s in (args.state or []) if str(s).strip()}
        if wanted:
            rows = [r for r in rows if r["state"] in wanted]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        width = max([9] + [len(r["state"]) for r in rows])
        for r in rows:
            print(f"{r['id']} {r['state']:<{width}} "
                  f"{r['owner'] or '-':<12} {r['title']}")
        return
    if args.action == "retime":
        rows = h.retime_budgets(apply=bool(getattr(args, "apply", False)))
        for r in rows:
            print(f"{r['id']}: timeout {r['old_timeout']}→{r['timeout']}m、"
                  f"lease {r['old_lease']}→{r['lease']}m  [{r['note']}]")
        if not rows:
            print("没有需要调整时间预算的在飞卡")
        elif getattr(args, "apply", False):
            print(f"已按复杂度调整 {len(rows)} 张卡（只调大，不调小）")
        else:
            print(f"（dry-run：{len(rows)} 张卡待调整；加 --apply 生效）")
        # 历史卡不改动，但把「当时给短了」的规模报出来，便于复盘出题口径
        closed_short = 0
        for _tid, c in h.cards().items():
            if c.get("state") not in ("done", "closed", "shelved"):
                continue
            b = task_budget(c, str(c.get("_body") or ""))
            if int(c.get("timeout_minutes") or 0) < b["timeout_minutes"]:
                closed_short += 1
        if closed_short:
            print(f"（另有 {closed_short} 张已关闭卡当时预算低于复杂度建议，"
                  f"历史卡不改动；新卡请用不传 --timeout 的自动估算）")
        return
    if args.action == "move":
        tid = str(args.id or "").strip()
        if not tid:
            raise HiveError("task move 需要 --id <T-xxxx> 和 --project <slug>")
        project = check_project_slug(getattr(args, "project", None))
        card = h.card(tid)
        current = project_of(card)
        src = h.dir / card_relpath(tid, current)
        dst = h.dir / card_relpath(tid, project)
        if not src.exists():
            raise HiveError(f"没有任务 {tid}（{src.relative_to(h.dir)} 不存在）")
        if dst.exists() and src.resolve() != dst.resolve():
            raise HiveError(
                f"{tid} 已存在于 {dst.relative_to(h.dir)}：同一个 tid 不允许在两个项目同时存在")
        if project == current:
            log(f"{tid} 已在项目 {project}，无需移动")
            return
        data, body = parse_card(src)
        if project == DEFAULT_PROJECT:
            data.pop("project", None)   # 默认组卡面不写这一行（零迁移）
        else:
            data["project"] = project
        # 先写卡面字段，再用 git mv 保留重命名跟踪；git mv 会拒绝覆盖。
        write_card(src, data, body)
        dst.parent.mkdir(parents=True, exist_ok=True)
        git(["mv", str(src.relative_to(h.dir)), str(dst.relative_to(h.dir))], h.dir)
        h._invalidate_project_index()
        h.commit_and_push(f"task move {tid} -> {project}",
                          [card_relpath(tid, project), card_relpath(tid, current)])
        # 提示远端分支需要重命名（不自动改写远端历史）。
        hints: list[str] = []
        for kind in ("claim", "res", "status"):
            old_ref = branch_ref(kind, tid, current)
            new_ref = branch_ref(kind, tid, project)
            if rev_parse(h.dir, f"origin/{old_ref}"):
                hints.append(
                    f"  {old_ref} → {new_ref}: "
                    f"git push origin origin/{old_ref}:refs/heads/{new_ref} "
                    f":refs/heads/{old_ref}")
        if hints:
            log(f"{tid} 已移到项目 {project}；以下远端分支需人工改名（不自动改写远端）：")
            for line in hints:
                log(line)
        else:
            log(f"{tid} 已移到项目 {project}（无远端 claim/res/status 分支需改名）")
        return
    if not args.title or not args.repo:
        raise HiveError("task new 需要 --title 和 --repo")
    tid = args.id or next_task_id(h.dir)
    project = check_project_slug(getattr(args, "project", None))
    # T-0606：系列是只读逻辑组，只落两个字段，不改变领取与状态机。
    from_discovery = str(getattr(args, "from_discovery", None) or "").strip()
    series_name, series_role = "", ""
    if getattr(args, "series", None):
        if hive_series is None:
            raise HiveError("缺少 hive_series.py：把它拷到 hive.py 同目录再试")
        try:
            series_name = hive_series.check_series_slug(args.series)
        except hive_series.SeriesError as e:
            raise HiveError(str(e)) from e
    if from_discovery:
        if hive_fde is None:
            raise HiveError("缺少 hive_fde.py：把它拷到 hive.py 同目录再试")
        if hive_series is not None:
            try:
                hive_series.check_series_slug(from_discovery)
            except hive_series.SeriesError as e:
                raise HiveError(str(e)) from e
        elif not __import__("re").match(r"^[a-z0-9][a-z0-9-]{0,31}$", from_discovery):
            raise HiveError(f"非法 --from-discovery 组名 {from_discovery!r}")
        if series_name and series_name != from_discovery:
            raise HiveError(
                f"--series={series_name} 与 --from-discovery={from_discovery} 冲突")
        series_name = from_discovery
    if getattr(args, "series_role", None) or series_name:
        series_role = str(getattr(args, "series_role", None) or "").strip()
        if series_role and (hive_series is None or
                            series_role not in hive_series.SERIES_ROLES):
            raise HiveError(
                f"非法 --series-role {series_role!r}：只能是 "
                + " / ".join(hive_series.SERIES_ROLES if hive_series else ()))
        elif getattr(args, "series_role", None) and not series_name:
            raise HiveError("--series-role 必须和 --series 一起给")
    rel = card_relpath(tid, project)
    # 显式 --id 也要跨项目查重：同号两份卡会让 result store（全局任务号作 key）串结果。
    if iter_card_paths(h.dir, tid):
        raise HiveError(f"{tid} 已存在")
    body = ""
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    elif args.body:
        body = args.body
    # 没显式给时间就按复杂度估：改一个文档和「40 个文件 + 全量回归」
    # 不该共用同一个 timeout；lease 还要覆盖派单等待、验收和写结果。
    # 优先级统一成字符串 P<n>：`--priority 2` 这种纯数字会让看板前端
    # `(t.priority || '').toUpperCase()` 直接抛 TypeError，整页刷新失败
    # （2026-12-11 现场：T-0771~T-0779 九张卡 priority: 2）。写卡时就归一。
    prio = str(args.priority or "").strip()
    if prio.isdigit():
        prio = "P" + prio
    # T-0797：从一次提交/当前工作区反推 paths，减少手算漏项。
    paths = [str(p) for p in (args.paths or [])]
    from_commit = getattr(args, "paths_from_commit", None)
    from_diff = bool(getattr(args, "paths_from_diff", False))
    if from_commit or from_diff:
        derived: list[str] = []
        if from_commit:
            derived += task_paths_from_commit(Path.cwd(), str(from_commit))
        if from_diff:
            derived += task_paths_from_diff(Path.cwd())
        for p in derived:
            if p not in paths:
                paths.append(p)
        if not paths:
            raise HiveError(
                "--paths-from-commit/--paths-from-diff 没反推出任何文件；"
                "确认当前目录是该仓的工作区、且提交/改动非空")
        log(f"从{'提交 ' + str(from_commit) if from_commit else ''}"
            f"{' / ' if from_commit and from_diff else ''}"
            f"{'当前 diff' if from_diff else ''}反推 paths：{len(paths)} 个文件")
    # T-0803：needs 词表必须在建卡时校验。复合词/死词会让卡永远派不出去，
    # 而且 dispatch 以前只报「能力缺失」，出题人看不出是自己写错了词。
    needs = [str(n) for n in (args.needs or [])]
    allow_unknown_needs = bool(getattr(args, "allow_unknown_needs", False))
    unknown_needs: list[str] = []
    if needs:
        try:
            vocab = needs_vocabulary(h.agents())
        except Exception:  # noqa: BLE001 —— 建卡不能被坏 agent 配置拖崩
            vocab = set()
        needs, unknown_needs = lint_needs(needs, vocab, allow_unknown_needs)
    # T-0801：verify 只准放可执行命令。坏判据必须在**建卡这一刻**拦下，
    # 而不是等 worker 跑完半小时才看到「verify 未通过」。
    verify_cmds = [str(c) for c in (args.verify or [])]
    verify_prose = bool(getattr(args, "verify_prose", False))
    bad_verify = lint_verify_commands(verify_cmds, prose=verify_prose)
    if bad_verify:
        lines = []
        for i, (cmd, reason) in enumerate(bad_verify, 1):
            lines.append(
                f"  第 {i} 条：{cmd!r}\n"
                f"    原因：{reason}\n"
                f"    合法形式（可直接粘贴）：{verify_lint_suggestion(cmd)}")
        raise HiveError(
            "verify 里有不像可执行命令的条目（T-0801）：\n" + "\n".join(lines) +
            "\n修法：把可执行命令留在 verify，口径说明移到 body；"
            "确需人工口径判据请加 --verify-prose（卡面会留 verify_prose: true，"
            "让总控一眼看出不是机器判据）。")
    # T-1377 / T-1390：FDE 字段（显式提供或 --from-discovery 推导）。
    fde_fields: dict = {}
    _fde_args = {
        "discovery_ref": getattr(args, "discovery_ref", None),
        "discovery_status": getattr(args, "discovery_status", None),
        "business_outcome": getattr(args, "business_outcome", None),
        "demo_ref": getattr(args, "demo_ref", None),
    }
    if from_discovery:
        if hive_fde is None:
            raise HiveError("缺少 hive_fde.py：把它拷到 hive.py 同目录再试")
        try:
            _fields = hive_fde.build_card_fde_from_discovery(
                h.dir, from_discovery, business_outcome=args.business_outcome,
                discovery_ref=getattr(args, "discovery_ref", None),
                discovery_status=getattr(args, "discovery_status", None),
                demo_ref=getattr(args, "demo_ref", None),
                series=getattr(args, "series", None))
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        series_name = str(_fields.pop("series", series_name))
        fde_fields = _fields
    elif any(str(v or "").strip() for v in _fde_args.values()):
        if hive_fde is None:
            raise HiveError("缺少 hive_fde.py：把它拷到 hive.py 同目录再试")
        try:
            fde_fields = hive_fde.build_new_card_fde_fields(**_fde_args)
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
    # T-1390：通用一致性校验（文档存在时，关联任务组必须等于系列）。
    if series_name and fde_fields.get("discovery_ref") and hive_fde is not None:
        try:
            rel_doc = hive_fde.validate_discovery_ref(
                fde_fields["discovery_ref"]).split("#", 1)[0]
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        doc_path = h.dir / rel_doc
        if doc_path.is_file():
            try:
                doc_info = hive_fde.parse_discovery_doc(
                    doc_path.read_text(encoding="utf-8", errors="replace"))
            except OSError as e:
                raise HiveError(f"Discovery 文档读不到：{rel_doc}（{e}）") from e
            doc_series = str(doc_info.get("series") or "").strip()
            if doc_series != series_name:
                raise HiveError(
                    f"Discovery 文档 {rel_doc} 的关联任务组={doc_series or '（空）'}"
                    f" 与系列 {series_name} 不一致")
    draft = {
        "paths": paths, "verify": verify_cmds,
        "needs": needs, "depends_on": args.depends or [],
        "priority": prio, "complexity": args.complexity or "",
    }
    budget = task_budget(draft, body)
    timeout = args.timeout if args.timeout is not None else budget["timeout_minutes"]
    lease = args.lease if args.lease is not None else budget["lease_minutes"]
    card = {
        "id": tid, "title": args.title, "repo": args.repo, "base": args.base,
        "state": "ready", "owner": None, "agent": None, "priority": prio,
        **({"project": project} if project != DEFAULT_PROJECT else {}),
        **({"series": series_name} if series_name else {}),
        "needs": needs, "paths": paths, "verify": verify_cmds,
        "depends_on": args.depends or [], "fresh": False, "lease_minutes": lease,
        "timeout_minutes": timeout, "created": iso(),
        "max_retries": args.max_retries,
        **fde_fields,
    }
    if args.complexity:
        card["complexity"] = args.complexity
    # 显式 --verify-prose 才写：这是「人工口径判据」的可见标记，不是默认行为。
    if verify_prose:
        card["verify_prose"] = True
    # 显式放行的未知 needs：卡面留死词清单，体检/看板才能把这类卡挑出来。
    if unknown_needs:
        card["allow_unknown_needs"] = True
        card["unknown_needs"] = unknown_needs
    # series_role 缺省 main：只在显式声明了非默认角色时才写卡面。
    if series_name and series_role and series_role != "main":
        card["series_role"] = series_role
    # 只在出题人真的声明了才写：空字段不该把每张旧卡的 frontmatter 都改一遍
    if getattr(args, "verify_requires", None):
        card["verify_requires"] = args.verify_requires
    # 机器硬条件（T-0600）：可重复传参，也接受一次逗号串；键名在这里就校验，
    # 写错键名必须在建卡时报错，而不是等某台机器领走才发现条件从没生效。
    machine_reqs: list[str] = []
    if getattr(args, "machine", None):
        if hive_machine is None:
            raise HiveError("缺少 hive_machine.py：把它拷到 hive.py 同目录再试")
        try:
            machine_reqs = hive_machine.requirements_from_flags(args.machine)
        except hive_machine.MachineError as e:
            raise HiveError(str(e)) from e
        if machine_reqs:
            card["machine_requirements"] = machine_reqs
    # 本机产物卡（T-0602）：一条 --local-artifacts 补齐三个字段，不让出题人手工拼。
    # manual: true 只是建议值（--no-manual 可关）；同键与 --machine 冲突时以本参数为准。
    if getattr(args, "local_artifacts", None):
        fields = local_artifacts_card_fields(
            args.local_artifacts, manual=not getattr(args, "no_manual", False))
        if hive_machine is None:
            raise HiveError("缺少 hive_machine.py：把它拷到 hive.py 同目录再试")
        try:
            machine_reqs = hive_machine.requirements_from_flags(
                list(machine_reqs or []) + list(fields["machine_requirements"]))
        except hive_machine.MachineError as e:
            raise HiveError(str(e)) from e
        card["machine_requirements"] = machine_reqs
        card["manual"] = bool(fields["manual"])
    (h.dir / rel).parent.mkdir(parents=True, exist_ok=True)
    write_card(h.dir / rel, card, body or f"# {args.title}\n")
    h.commit_and_push(f"task: add {tid} {args.title}", [rel])
    h._invalidate_project_index()
    log(f"已创建 {tid}；时间预算 timeout={timeout}m lease={lease}m "
        f"（{budget['note']}）")
    if series_name:
        log(f"{tid} 属于系列 {series_name}"
            f"（角色 {series_role or 'main'}）")
    if machine_reqs:
        log(f"{tid} 机器条件：{machine_text_of(card)}")
    if getattr(args, "local_artifacts", None):
        log(f"{tid} 本机产物卡：结果物只存在于 {args.local_artifacts}，"
            f"manual={'true' if card.get('manual') else 'false'}")


def _series_rows(h: "Hive") -> dict:
    """卡面 + 显示态 + owner + 项目，供系列聚合用（只读，不改任何东西）。"""
    out = {}
    for tid, c in h.cards().items():
        res = h.result_info(tid) or {}
        claim = h.claim_info(tid) or {}
        owner = c.get("owner") or claim.get("agent") or ""
        if not owner and res.get("status") in ("done", "failed"):
            owner = str(res.get("agent") or "")
        row = dict(c)
        row["id"] = tid
        row["state"] = h.display_state(c, claim, res)
        row["owner"] = owner
        row["project"] = project_of(c)
        # 最近活动：创建 / 领取 / 交付里最晚的那个时间点（ISO 串按字典序可比）。
        row["_activity"] = max(str(c.get("created") or ""),
                               str(claim.get("claimed_at") or ""),
                               str(res.get("finished_at") or ""))
        out[tid] = row
    return out


def _series_verify_text(s, rows: dict) -> str:
    done, total = hive_series.verify_progress(s, rows)
    if not total:
        return "无收尾核验卡"
    return f"{done}/{total}"


def _series_last_activity(s, rows: dict) -> str:
    return hive_series.last_activity(s, rows)


def _print_series_list(groups: dict, rows: dict) -> None:
    if not groups:
        print("（没有任何带 series 的卡）")
        return
    print(f"{'SERIES':<32} {'RANGE':<22} {'PROGRESS':<10} "
          f"{'BLOCK':<6} {'VERIFY':<8} LAST")
    for name in sorted(groups):
        s = groups[name]
        done = s.by_state.get("done", 0)
        progress = f"{done}/{s.count}"
        print(f"{name:<32} {s.range_text():<22} {progress:<10} "
              f"{len(s.blocking):<6} {_series_verify_text(s, rows):<8} "
              f"{_series_last_activity(s, rows)}")
    print(f"\n共 {len(groups)} 个系列。用 `hive series show <name>` 看成员明细。")


def _series_member_rows(s, rows: dict) -> list:
    """明细行：真实成员 + 跳号占位（跳号永远不是成员）。"""
    return hive_series.detail_rows(s, rows)


def _print_series_detail(s, rows: dict) -> None:
    done = s.by_state.get("done", 0)
    status = "已完成" if s.complete else "未完成"
    print(f"系列 {s.name}   {s.range_text()}")
    print(f"状态 {status} · done {done}/{s.count} · "
          f"收尾核验 {_series_verify_text(s, rows)} · "
          f"最近活动 {_series_last_activity(s, rows) or '—'}")
    if s.owners:
        print(f"owner：{'、'.join(s.owners)}")
    for reason in s.reasons:
        print(f"  - {reason}")
    print()
    print(f"{'ID':<8} {'STATE':<10} {'ROLE':<9} {'PROJECT':<16} "
          f"{'OWNER':<14} TITLE")
    for row in _series_member_rows(s, rows):
        if row["gap"]:
            print(f"{row['id']:<8} {'—':<10} {'—':<9} {'—':<16} "
                  f"{'—':<14} {row['note']}（跳号）")
            continue
        print(f"{row['id']:<8} {row['state']:<10} {row['role']:<9} "
              f"{row['project']:<16} {(row['owner'] or '-'):<14} {row['title']}")


def _series_tag(h: "Hive", args) -> None:
    try:
        name = hive_series.check_series_slug(args.name)
    except hive_series.SeriesError as e:
        raise HiveError(str(e)) from e
    tids = [str(t).strip() for t in (args.tids or []) if str(t).strip()]
    if not tids:
        raise HiveError("series tag 至少要给一个任务号：hive series tag <name> T-0600 ...")
    role = str(getattr(args, "series_role", None) or "").strip()
    if role and role not in hive_series.SERIES_ROLES:
        raise HiveError("非法 --series-role %r：只能是 %s"
                        % (role, " / ".join(hive_series.SERIES_ROLES)))
    # 先全体校验再动手：半途发现任务号不存在，会留下「打了一半」的系列。
    targets = []
    missing = []
    for tid in tids:
        paths = iter_card_paths(h.dir, tid)
        if not paths:
            missing.append(tid)
            continue
        targets.append((tid, paths[0]))
    if missing:
        raise HiveError("没有这些任务：" + "、".join(missing))

    changed, skipped = 0, 0
    for tid, path in targets:
        data, body = parse_card(path)
        current = str(data.get("series") or "").strip()
        current_role = hive_series.series_role_of(data)
        want_role = role or current_role
        if current == name and (not role or current_role == want_role):
            skipped += 1
            continue
        data["series"] = name
        if want_role != "main":
            data["series_role"] = want_role
        else:
            data.pop("series_role", None)
        write_card(path, data, body)
        h.commit_and_push(f"series tag {name} {tid}",
                          [card_relpath(tid, project_of_dir(path, h.dir))])
        changed += 1
        log(f"{tid} → 系列 {name}（角色 {want_role}）")
    log(f"系列 {name}：已打标 {changed} 张，跳过 {skipped} 张（已是本系列）")


def cmd_series(args) -> None:
    """`hive series list/show/tag`。只读聚合 + 批量打标，没有任何调度副作用。"""
    if hive_series is None:
        raise HiveError("缺少 hive_series.py：把它拷到 hive.py 同目录再试")
    h = Hive(args.dir)
    action = str(getattr(args, "action", "") or "list")
    if action == "tag":
        _series_tag(h, args)
        return

    rows = _series_rows(h)
    if action == "show":
        try:
            name = hive_series.check_series_slug(args.name)
        except hive_series.SeriesError as e:
            raise HiveError(str(e)) from e
        s = hive_series.collect(rows).get(name)
        if s is None:
            raise HiveError(f"没有系列 {name}（没有任何卡的 series 指向它）")
        if getattr(args, "json", False):
            payload = dict(s.to_dict())
            payload["range"] = s.range_text()
            payload["last_activity"] = _series_last_activity(s, rows)
            payload["verify"] = _series_verify_text(s, rows)
            payload["verify_done"], payload["verify_total"] = \
                hive_series.verify_progress(s, rows)
            payload["progress"] = {"done": s.by_state.get("done", 0),
                                   "total": s.count}
            payload["member_rows"] = _series_member_rows(s, rows)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        if getattr(args, "brief", False):
            print(hive_series.brief(s, rows))
            return
        _print_series_detail(s, rows)
        return

    # list
    wanted = str(getattr(args, "project", None) or "").strip()
    if wanted:
        rows = {t: r for t, r in rows.items()
                if str(r.get("project") or "default") == wanted}
    groups = hive_series.collect(rows)
    if getattr(args, "json", False):
        payload = []
        for name in sorted(groups):
            s = groups[name]
            item = s.to_dict()
            item["range"] = s.range_text()
            item["last_activity"] = _series_last_activity(s, rows)
            item["verify"] = _series_verify_text(s, rows)
            payload.append(item)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _print_series_list(groups, rows)


def cmd_plan(args) -> None:
    """`hive plan show|append-change`：轻量计划读取与变更记录登记（T-1389）。"""
    if hive_plan is None:
        raise HiveError("缺少 hive_plan.py：把它拷到 hive.py 同目录再试")
    h = Hive(args.dir)
    action = str(getattr(args, "action", "") or "show")
    try:
        group = hive_plan.validate_group(getattr(args, "group", ""))
    except hive_plan.PlanError as e:
        raise HiveError(str(e)) from e
    rel = f"plans/{group}-plan.md"
    path = h.dir / rel
    if not path.is_file():
        raise HiveError(f"计划不存在：{rel}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise HiveError(f"计划读不到：{rel}（{e}）") from e
    if action == "show":
        parsed = hive_plan.parse_plan(text)
        if getattr(args, "json", False):
            payload = dict(parsed)
            payload["group"] = group
            payload["path"] = rel
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        print(hive_plan.format_plan(group, parsed))
        return
    if action == "append-change":
        try:
            new_text = hive_plan.append_change(
                text, getattr(args, "change", "") or "",
                getattr(args, "reason", "") or "",
                getattr(args, "impact", "") or "",
                getattr(args, "date", None))
        except hive_plan.PlanError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "dry_run", False):
            print(new_text, end="" if new_text.endswith("\n") else "\n")
            return
        path.write_bytes(new_text.encode("utf-8"))
        h.commit_and_push(f"plan: append change {group}", [rel])
        log(f"已追加变更记录：{rel}")
        return
    raise HiveError(f"未知 plan 动作：{action}")


def cmd_discovery(args) -> None:
    """`hive discovery list|show|new`：Discovery 文档生命周期查询与建档（T-1386）。"""
    if hive_discovery is None:
        raise HiveError("缺少 hive_discovery.py：把它拷到 hive.py 同目录再试")
    h = Hive(args.dir)
    action = str(getattr(args, "action", "") or "list")
    if action == "list":
        rows = hive_discovery.list_docs(h.dir)
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        print(hive_discovery.format_list(rows))
        return
    if action == "renewal-due":
        try:
            r = hive_discovery.renewal_due(
                h.dir, days=getattr(args, "days", 30))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(hive_discovery.format_renewal_due(r))
        if any(g.get("due") for g in r.get("groups") or []):
            raise SystemExit(1)
        return
    if action == "show":
        try:
            detail = hive_discovery.show_doc(h.dir, getattr(args, "group", ""))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(detail, ensure_ascii=False, indent=2))
            return
        print(hive_discovery.format_show(detail))
        return
    if action == "new":
        try:
            rel = hive_discovery.new_doc(
                h.dir, getattr(args, "group", ""), getattr(args, "scenario", ""))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"discovery: new {getattr(args, 'group', '').strip()}", [rel])
        log(f"已创建 Discovery 文档 {rel}（状态：待访谈）")
        return
    if action == "sign":
        try:
            r = hive_discovery.sign_doc(
                h.dir, getattr(args, "group", ""), getattr(args, "by", "") or "",
                getattr(args, "role", "") or "", getattr(args, "note", "") or "",
                cosigners=getattr(args, "cosigner", None))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"discovery: sign {r['series']}",
                          [r["doc"], r["sign_json"]])
        print(f"已签字：组 {r['series']}；签字人 {r['signer']}（{r['role']}）；"
              f"seq={r['seq']}；doc_sha256={r['doc_sha256']}；hash={r['hash']}；"
              f"记录 {r['sign_json']}")
        return
    if action == "expire":
        try:
            r = hive_discovery.expire_doc(
                h.dir, getattr(args, "group", ""), getattr(args, "reason", "") or "",
                getattr(args, "by", "") or "")
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"discovery: expire {r['series']}",
                          [r["doc"], r["sign_json"]])
        print(f"已过期：组 {r['series']}；操作人 {r['signer'] or '（未填）'}；"
              f"原因 {r['reason']}；seq={r['seq']}；doc_sha256={r['doc_sha256']}；"
              f"hash={r['hash']}；记录 {r['sign_json']}")
        return
    if action == "renew":
        try:
            r = hive_discovery.renew_doc(
                h.dir, getattr(args, "group", ""), getattr(args, "by", "") or "",
                getattr(args, "role", "") or "", getattr(args, "note", "") or "",
                cosigners=getattr(args, "cosigner", None))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"discovery: renew {r['series']}",
                          [r["doc"], r["sign_json"]])
        print(f"已续签：组 {r['series']}；续签人 {r['signer']}（{r['role']}）；"
              f"seq={r['seq']}；doc_sha256={r['doc_sha256']}；hash={r['hash']}；"
              f"记录 {r['sign_json']}")
        return
    if action == "diff":
        try:
            r = hive_discovery.diff_doc(h.dir, getattr(args, "group", ""))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return
        print(hive_discovery.format_diff(r))
        return
    if action == "history":
        try:
            rows = hive_discovery.history_doc(h.dir, getattr(args, "group", ""))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        print(hive_discovery.format_history(rows))
        return
    if action == "verify":
        try:
            r = hive_discovery.verify_doc(h.dir, getattr(args, "group", ""))
        except hive_discovery.DiscoveryError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(hive_discovery.format_verify(r))
        if not r.get("ok"):
            raise SystemExit(1)
        return
    if action == "attest":
        sub = str(getattr(args, "group", "") or "").strip()
        name = str(getattr(args, "target", "") or "").strip()
        if sub == "add":
            try:
                r = hive_discovery.attest_add(
                    h.dir, name, getattr(args, "provider", "") or "",
                    getattr(args, "signer", "") or "",
                    getattr(args, "file", "") or "",
                    at=getattr(args, "at", "") or "",
                    note=getattr(args, "note", "") or "")
            except hive_discovery.DiscoveryError as e:
                raise HiveError(str(e)) from e
            paths = [r["attest_json"]]
            proof = (r.get("attest") or {}).get("proof")
            if proof and proof not in paths:
                paths.append(proof)
            h.commit_and_push(f"discovery: attest add {r['series']}", paths)
            item = r.get("attest") or {}
            print(f"已登记外部签署凭证：组 {r['series']}；seq={item.get('seq')}；"
                  f"provider={item.get('provider')}；signer={item.get('signer')}；"
                  f"proof={item.get('proof')}；记录 {r['attest_json']}")
            return
        if sub == "sign":
            try:
                r = hive_discovery.attest_sign(
                    h.dir, name, getattr(args, "signer", "") or "",
                    getattr(args, "role", "") or "",
                    getattr(args, "key_file", "") or "",
                    at=getattr(args, "at", "") or "",
                    note=getattr(args, "note", "") or "")
            except hive_discovery.DiscoveryError as e:
                raise HiveError(str(e)) from e
            paths = [r["attest_json"]]
            for p in (r.get("proof"),):
                if p and p not in paths:
                    paths.append(p)
            h.commit_and_push(f"discovery: attest sign {r['series']}", paths)
            item = r.get("attest") or {}
            print(f"已签发外部签署凭证（local-hmac）：组 {r['series']}；"
                  f"seq={item.get('seq')}；provider={item.get('provider')}；"
                  f"signer={item.get('signer')}；algorithm={r.get('algorithm')}；"
                  f"proof={r.get('proof')}；记录 {r['attest_json']}")
            return
        if sub == "revoke":
            try:
                r = hive_discovery.attest_revoke(
                    h.dir, name, reason=getattr(args, "reason", "") or "",
                    by=getattr(args, "by", "") or "")
            except hive_discovery.DiscoveryError as e:
                raise HiveError(str(e)) from e
            paths = [r["attest_json"]]
            h.commit_and_push(f"discovery: attest revoke {r['series']}", paths)
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
                return
            if r.get("already_revoked"):
                print(f"外部签署凭证已吊销（幂等）：组 {r['series']}；"
                      f"revoked_at={r.get('revoked_at')}；"
                      f"by={r.get('revoked_by') or '—'}；"
                      f"reason={r.get('revoked_reason') or '—'}")
            else:
                print(f"已吊销外部签署凭证：组 {r['series']}；seq={r.get('seq')}；"
                      f"revoked_at={r.get('revoked_at')}；"
                      f"by={r.get('revoked_by') or '—'}；"
                      f"reason={r.get('revoked_reason') or '—'}；记录 {r['attest_json']}")
            return
        if sub == "verify":
            if getattr(args, "all_groups", False):
                try:
                    r = hive_discovery.attest_verify_all(
                        h.dir, key_file=getattr(args, "key_file", "") or None)
                except hive_discovery.DiscoveryError as e:
                    raise HiveError(str(e)) from e
                if getattr(args, "json", False):
                    print(json.dumps(r, ensure_ascii=False, indent=2))
                else:
                    print(hive_discovery.format_attest_verify_all(r))
                if not r.get("ok"):
                    raise SystemExit(1)
                return
            try:
                r = hive_discovery.attest_verify(
                    h.dir, name, key_file=getattr(args, "key_file", "") or None)
            except hive_discovery.DiscoveryError as e:
                raise HiveError(str(e)) from e
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
            else:
                print(hive_discovery.format_attest_verify(r))
            if not r.get("ok"):
                raise SystemExit(1)
            return
        if sub == "show":
            try:
                r = hive_discovery.attest_show(h.dir, name)
            except hive_discovery.DiscoveryError as e:
                raise HiveError(str(e)) from e
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
                return
            print(hive_discovery.format_attest(r))
            return
        raise HiveError(
            f"未知 discovery attest 子动作：{sub!r}（支持 add / sign / verify / revoke / show）")
    raise HiveError(f"未知 discovery 动作：{action}")


def cmd_contract(args) -> None:
    """`hive contract list|show|new|status`：签约台账（T-1418，fde.contract/v1）。"""
    if hive_contract is None:
        raise HiveError("缺少 hive_contract.py：把它拷到 hive.py 同目录再试")
    h = Hive(args.dir)
    action = str(getattr(args, "action", "") or "list")
    if action == "list":
        rows = hive_contract.list_contracts(h.dir)
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        print(hive_contract.format_list(rows))
        return
    if action == "show":
        try:
            detail = hive_contract.load_contract(h.dir, getattr(args, "group", ""))
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(detail, ensure_ascii=False, indent=2))
            return
        print(hive_contract.format_show(detail))
        return
    if action == "new":
        group = getattr(args, "group", "")
        try:
            rel = hive_contract.new_contract(
                h.dir, group, getattr(args, "customer", "") or "",
                getattr(args, "contract_no", "") or "",
                getattr(args, "scope", "") or "",
                getattr(args, "start", "") or "",
                getattr(args, "end", "") or "",
                deliverables=getattr(args, "deliverables", None),
                status=getattr(args, "status_opt", "draft") or "draft")
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"contract: new {str(group).strip()}", [rel])
        print(f"已新建合同台账：{rel}")
        return
    if action == "status":
        group = str(getattr(args, "group", "") or "").strip()
        value = str(getattr(args, "value", "") or "").strip()
        try:
            data = hive_contract.set_contract_status(h.dir, group, value)
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"contract: status {group} -> {value}",
                          [f"contracts/{group}.json"])
        print(f"已更新合同状态：组 {group} → {data.get('status')}")
        return
    if action == "renew":
        group = str(getattr(args, "group", "") or "").strip()
        dry = bool(getattr(args, "dry_run", False))
        try:
            r = hive_contract.renew_contract(
                h.dir, group, getattr(args, "end", "") or "", dry_run=dry)
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
        if not dry:
            h.commit_and_push(f"contract: renew {group}", [f"contracts/{group}.json"])
        tag = "dry-run（未写盘）" if dry else "已写盘"
        print(f"合同续签[{tag}]：组 {r['series']}；end {r['old_end']} -> "
              f"{r['new_end']}；at {r['at']}；history {r['history_count']} 条")
        return
    if action == "end":
        group = str(getattr(args, "group", "") or "").strip()
        try:
            data = hive_contract.end_contract(h.dir, group)
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"contract: end {group}", [f"contracts/{group}.json"])
        print(f"合同已结束：组 {group}；status={data.get('status')}；"
              f"ended_at={data.get('ended_at')}")
        return
    if action == "milestone":
        sub = str(getattr(args, "group", "") or "").strip()
        group = str(getattr(args, "value", "") or "").strip()
        mname = getattr(args, "name", "") or ""
        try:
            if sub == "add":
                r = hive_contract.milestone_add(
                    h.dir, group, mname, getattr(args, "due", "") or "")
                h.commit_and_push(f"contract: milestone add {r['series']}",
                                  [f"contracts/{r['series']}.json"])
                if getattr(args, "json", False):
                    print(json.dumps(r, ensure_ascii=False, indent=2))
                    return
                m = r["milestone"]
                print(f"已新增合同里程碑：组 {r['series']}；{m['name']} "
                      f"due={m['due']}；共 {r['count']} 个")
                return
            if sub == "list":
                rows = hive_contract.milestone_list(h.dir, group)
                if getattr(args, "json", False):
                    print(json.dumps(rows, ensure_ascii=False, indent=2))
                    return
                print(hive_contract.format_milestones(rows))
                return
            if sub == "done":
                r = hive_contract.milestone_done(h.dir, group, mname)
                h.commit_and_push(f"contract: milestone done {r['series']}",
                                  [f"contracts/{r['series']}.json"])
                if getattr(args, "json", False):
                    print(json.dumps(r, ensure_ascii=False, indent=2))
                    return
                tag = "已完成（幂等）" if r.get("already_done") else "已完成"
                print(f"合同里程碑[{tag}]：组 {r['series']}；{r['name']}；"
                      f"done_at={r['done_at']}")
                return
            raise HiveError(
                f"未知 contract milestone 子动作：{sub!r}（支持 add / list / done）")
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
    if action == "expiring":
        within = int(getattr(args, "within", 30) or 0)
        try:
            rows = hive_contract.expiring_contracts(h.dir, within=within)
        except hive_contract.ContractError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        print(hive_contract.format_expiring(rows, within=within))
        return
    raise HiveError(f"未知 contract 动作：{action}")


def cmd_tenant(args) -> None:
    """`hive tenant list|show|new|check`：多租户模型（T-1419，fde.tenant/v1）。"""
    if hive_tenant is None:
        raise HiveError("缺少 hive_tenant.py：把它拷到 hive.py 同目录再试")
    h = Hive(args.dir)
    action = str(getattr(args, "action", "") or "list")
    if action == "list":
        rows = hive_tenant.load_tenants(h.dir)
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        print(hive_tenant.format_list(rows))
        return
    if action == "show":
        try:
            detail = hive_tenant.load_tenant(h.dir, getattr(args, "tenant", ""))
        except hive_tenant.TenantError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(detail, ensure_ascii=False, indent=2))
            return
        print(hive_tenant.format_show(detail))
        print(hive_tenant.format_tenant_counts(
            hive_tenant.tenant_card_counts(h.dir, detail)))
        return
    if action == "new":
        tname = getattr(args, "tenant", "")
        try:
            rel = hive_tenant.new_tenant(
                h.dir, tname, getattr(args, "name", "") or "",
                getattr(args, "series", None) or [])
        except hive_tenant.TenantError as e:
            raise HiveError(str(e)) from e
        h.commit_and_push(f"tenant: new {str(tname).strip()}", [rel])
        print(f"已新建租户档案：{rel}")
        return
    if action in ("assign", "remove"):
        tname = str(getattr(args, "tenant", "") or "").strip()
        series = list(getattr(args, "series_pos", None) or [])
        if not series:
            series = list(getattr(args, "series", None) or [])
        try:
            if action == "assign":
                r = hive_tenant.assign_series(h.dir, tname, series)
            else:
                r = hive_tenant.remove_series(h.dir, tname, series)
        except hive_tenant.TenantError as e:
            raise HiveError(str(e)) from e
        if r.get("changed"):
            h.commit_and_push(f"tenant: {action} {r['tenant']}", [r["path"]])
        if action == "assign":
            print(f"租户 {r['tenant']} series 分配完成："
                  f"新增 {r['added'] or '无'}；已存在(跳过) {r['skipped'] or '无'}；"
                  f"当前 series={r['series']}")
        else:
            print(f"租户 {r['tenant']} series 移除完成："
                  f"移除 {r['removed'] or '无'}；不存在(跳过) {r['skipped'] or '无'}；"
                  f"当前 series={r['series']}")
        return
    if action == "audit":
        r = hive_tenant.audit_tenants(h.dir)
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(hive_tenant.format_audit(r))
        if not r.get("ok"):
            raise SystemExit(1)
        return
    if action == "check":
        issues = hive_tenant.tenancy_issues(h.dir)
        if getattr(args, "json", False):
            print(json.dumps({"ok": not issues, "errors": len(issues),
                              "issues": issues}, ensure_ascii=False, indent=2))
        else:
            print(hive_tenant.format_check(issues))
        if issues:
            raise SystemExit(1)
        return
    raise HiveError(f"未知 tenant 动作：{action}")


def cmd_fde(args) -> None:
    """`hive fde brief [<组>|--all] [--json] [--out FILE]`：一页 FDE 简报（T-1420/T-1454，只读）。"""
    if hive_fde_brief is None:
        raise HiveError("缺少 hive_fde_brief.py：把它拷到 hive.py 同目录再试")
    h = Hive(args.dir)
    action = str(getattr(args, "action", "") or "brief")
    if action == "brief":
        out_file = str(getattr(args, "out", "") or "").strip()
        if getattr(args, "all_groups", False):
            try:
                data = hive_fde_brief.build_all_briefs(h.dir)
            except hive_fde_brief.BriefError as e:
                raise HiveError(str(e)) from e
            if getattr(args, "json", False):
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            else:
                text = hive_fde_brief.format_all_briefs(data)
        else:
            try:
                data = hive_fde_brief.build_brief(h.dir, getattr(args, "group", ""))
            except hive_fde_brief.BriefError as e:
                raise HiveError(str(e)) from e
            if getattr(args, "json", False):
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            else:
                text = hive_fde_brief.format_brief(data)
        if out_file:
            try:
                out_path = Path(out_file).expanduser()
                if out_path.parent and not out_path.parent.exists():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(text.encode("utf-8"))
            except OSError as e:
                raise HiveError(f"写入 --out 失败：{e}") from e
        sys.stdout.write(text)
        return
    if action == "risk":
        if hive_fde_risk is None:
            raise HiveError("缺少 hive_fde_risk.py：把它拷到 hive.py 同目录再试")
        out_file = str(getattr(args, "out", "") or "").strip()
        only_group = str(getattr(args, "group_opt", "") or "").strip()
        if not only_group and not getattr(args, "all_groups", False):
            only_group = str(getattr(args, "group", "") or "").strip()
        report = hive_fde_risk.build_risk_report(
            h.dir, only_group=only_group or None)
        if getattr(args, "json", False):
            text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        else:
            text = hive_fde_risk.format_risk(report)
        if out_file:
            try:
                out_path = Path(out_file).expanduser()
                if out_path.parent and not out_path.parent.exists():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(text.encode("utf-8"))
            except OSError as e:
                raise HiveError(f"写入 --out 失败：{e}") from e
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        if hive_fde_risk.has_high_risk(report):
            raise SystemExit(1)
        return
    if action == "export":
        if hive_fde_export is None:
            raise HiveError("缺少 hive_fde_export.py：把它拷到 hive.py 同目录再试")
        out_file = str(getattr(args, "out", "") or "").strip()
        fmt = str(getattr(args, "fmt", "") or "json").strip().lower()
        if fmt not in ("html", "json", "md"):
            raise HiveError(f"非法 --format {fmt!r}（支持 html / json / md）")
        only_group = str(getattr(args, "group_opt", "") or "").strip()
        if (not only_group and not getattr(args, "all_groups", False)
                and str(getattr(args, "group", "") or "").strip()):
            only_group = str(getattr(args, "group", "") or "").strip()
        try:
            data = hive_fde_export.build_export(
                h.dir, only_group=only_group or None)
        except hive_fde_export.ExportError as e:
            raise HiveError(str(e)) from e
        if fmt == "json":
            text = hive_fde_export.format_export_json(data)
        elif fmt == "md":
            text = hive_fde.render_export_md(data)
        else:
            text = hive_fde_export.render_export_html(data)
        if out_file:
            try:
                out_path = Path(out_file).expanduser()
                if out_path.parent and not out_path.parent.exists():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(text.encode("utf-8"))
            except OSError as e:
                raise HiveError(f"写入 --out 失败：{e}") from e
        sys.stdout.write(text)
        return
    if action == "checklist":
        if hive_fde_checklist is None:
            raise HiveError("缺少 hive_fde_checklist.py：把它拷到 hive.py 同目录再试")
        group = (str(getattr(args, "group", "") or "").strip()
                 or str(getattr(args, "group_opt", "") or "").strip())
        try:
            data = hive_fde_checklist.build_checklist(h.dir, group)
        except hive_fde_checklist.ChecklistError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(hive_fde_checklist.format_checklist(data))
        if not data.get("ok"):
            raise SystemExit(1)
        return
    if action == "bundle":
        if hive_fde_bundle is None:
            raise HiveError("缺少 hive_fde_bundle.py：把它拷到 hive.py 同目录再试")
        first = str(getattr(args, "group", "") or "").strip()
        second = str(getattr(args, "arg2", "") or "").strip()
        if first == "sign":
            zip_path = second or str(getattr(args, "group_opt", "") or "").strip()
            try:
                r = hive_fde.sign_bundle(
                    zip_path, getattr(args, "key_file", "") or "", root=h.dir)
            except hive_fde.FdeError as e:
                raise HiveError(str(e)) from e
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
            else:
                print(hive_fde.format_bundle_sign(r))
            return
        if first == "verify":
            zip_path = second or str(getattr(args, "group_opt", "") or "").strip()
            try:
                r = hive_fde.verify_bundle_with_sig(
                    zip_path, key_file=getattr(args, "key_file", "") or None,
                    root=h.dir)
            except hive_fde.FdeError as e:
                raise HiveError(str(e)) from e
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
            else:
                print(hive_fde.format_bundle_verify(r))
            if not r.get("ok"):
                raise SystemExit(1)
            return
        try:
            r = hive_fde_bundle.build_bundle(
                h.dir, first, str(getattr(args, "out", "") or ""))
        except hive_fde_bundle.BundleError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(hive_fde_bundle.format_bundle_result(r))
        return
    if action == "backup":
        out_file = str(getattr(args, "out", "") or "").strip()
        try:
            r = hive_fde.backup_governance(h.dir, out_file)
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(hive_fde.format_backup_result(r))
        return
    if action == "restore":
        zip_path = (str(getattr(args, "group", "") or "").strip()
                    or str(getattr(args, "group_opt", "") or "").strip())
        apply_flag = (bool(getattr(args, "apply", False))
                      and not bool(getattr(args, "dry_run", False)))
        try:
            r = hive_fde.restore_governance(
                h.dir, zip_path, apply=apply_flag,
                force=bool(getattr(args, "force", False)))
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(hive_fde.format_restore_result(r))
        if apply_flag and not r.get("ok"):
            raise SystemExit(1)
        return
    if action == "events":
        group = str(getattr(args, "group", "") or "").strip()
        if not group:
            group = str(getattr(args, "group_opt", "") or "").strip()
        try:
            data = hive_fde.build_events(
                h.dir, group=group or None,
                all_groups=bool(getattr(args, "all_groups", False)))
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(hive_fde.format_events(data))
        return
    if action == "release-notes":
        group = str(getattr(args, "group", "") or "").strip()
        if not group:
            group = str(getattr(args, "group_opt", "") or "").strip()
        out_file = str(getattr(args, "out", "") or "").strip()
        try:
            data = hive_fde.build_release_notes(h.dir, group)
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            text = hive_fde.format_release_notes(data)
        if out_file:
            try:
                out_path = Path(out_file).expanduser()
                if out_path.parent and not out_path.parent.exists():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(text.encode("utf-8"))
            except OSError as e:
                raise HiveError(f"写入 --out 失败：{e}") from e
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        return
    if action == "portfolio":
        out_file = str(getattr(args, "out", "") or "").strip()
        try:
            data = hive_fde.build_portfolio(h.dir)
        except hive_fde.FdeError as e:
            raise HiveError(str(e)) from e
        if getattr(args, "json", False):
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            text = hive_fde.format_portfolio(data)
        if out_file:
            try:
                out_path = Path(out_file).expanduser()
                if out_path.parent and not out_path.parent.exists():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(text.encode("utf-8"))
            except OSError as e:
                raise HiveError(f"写入 --out 失败：{e}") from e
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        return
    raise HiveError(
        f"未知 fde 动作：{action}（支持 brief <组> / brief --all / risk / export / checklist <组> / bundle <组> --out <zip> / bundle sign <zip> --key-file <key> / bundle verify <zip> [--key-file <key>] / backup --out <zip> / restore <zip> / events [--group G|--all] / release-notes <组> / portfolio）")
DRAFT_TEMPLATE = """---
id: {tid}
title: （一句话说清要做什么）
repo: {repo}
base: main
state: draft
owner: null
agent: null
priority: P1
needs: []
paths: []
verify: []
depends_on: []
lease_minutes: 180
timeout_minutes: 120
created: {now}
---

> 第一次接 hive？先读 `docs/AGENT快速上手.md`（agent 视角的接入指南）。

## 背景

（为什么需要做这件事？现在卡在哪？引用具体现象，别写「为了更好」这种空话。）

## 目标

（要改哪些文件、加什么能力、验收标准是什么。能列点就列点。）

## 红线

（不许动什么、不许引入什么、不许改什么行为。）

## 验收

（`git show --stat HEAD` 应该覆盖哪些路径？verify 全过之外还有什么？）
"""


def draft_lint(card: dict, tid: str, agents: dict, cards: dict) -> tuple[list, list]:
    """校验一张草稿卡。返回 (errors, warnings)。

    error 会挡住转正；warning 只是提醒。判定规则写在这里，
    让 `hive doctor` 和 `hive draft adopt` 共用同一套。
    """
    errors: list[str] = []
    warns: list[str] = []
    repo = card.get("repo") or ""
    if not repo:
        errors.append("没填 repo")
    elif not any(repo in (a.get("repos") or {}) for a in agents.values()):
        errors.append(f"repo {repo!r} 没有任何 agent 登记 —— 这张卡永远派不出去")
    if not (card.get("verify") or []):
        errors.append("一条 verify 都没有（没有验收机的卡不能转正）")
    else:
        v = _verify_verdict(card.get("verify") or [], with_codes=False)
        if not v["has_strong"]:
            errors.append(
                "没有强验收：全是 grep/test -f 这类只查痕迹的命令，"
                "agent 靠改个字符串就能糊弄过去（加一条 pytest 之类的）")
    if not (card.get("paths") or []):
        warns.append("没声明 paths，改动范围不受约束")
    needs = card.get("needs") or []
    have = set()
    for a in agents.values():
        have |= set(a.get("abilities") or []) | set(a.get("capabilities") or [])
    lack = [n for n in needs if n not in have]
    if lack:
        errors.append(f"能力 {', '.join(lack)} 没有任何 agent 满足 —— 会变成僵尸卡")
    for d in (card.get("depends_on") or []):
        if d not in cards:
            errors.append(f"依赖了不存在的卡 {d}")
    if not (card.get("title") or "").strip():
        errors.append("没填 title")
    return errors, warns


def _draft_name(file: str | None) -> str | None:
    """用户给 'T-0100' 或 'T-0100.md' 都认，统一补上 .md。"""
    if not file:
        return None
    return file if file.endswith(".md") else file + ".md"


def cmd_draft(args) -> None:
    h = Hive(args.dir)
    h.sync_main()
    ddir = h.dir / "drafts"
    args.file = _draft_name(args.file)
    if args.action == "list":
        files = sorted(ddir.glob("*.md"))
        if not files:
            print("（没有草稿）")
            return
        for p in files:
            data, _ = parse_card(p)
            print(f"{p.name:<28} {data.get('title') or '(未填标题)'}")
        return
    if args.action == "lint":
        agents = h.agents()
        cards = h.cards()
        files = [ddir / args.file] if args.file else sorted(ddir.glob("*.md"))
        bad = 0
        for p in files:
            if not p.exists():
                raise HiveError(f"草稿不存在：{p}")
            data, _ = parse_card(p)
            errors, warns = draft_lint(data, data.get("id") or p.stem, agents, cards)
            for w in warns:
                print(f"[WARN] {p.name}: {w}")
            for e in errors:
                print(f"[ERR ] {p.name}: {e}")
            if errors:
                bad += 1
            else:
                print(f"[ OK ] {p.name}")
        if bad:
            sys.exit(1)
        return
    if args.action == "adopt":
        src = ddir / args.file
        if not src.exists():
            raise HiveError(f"草稿不存在：{src}")
        data, body = parse_card(src)
        errors, warns = draft_lint(data, data.get("id") or src.stem,
                                   h.agents(), h.cards())
        if errors:
            for e in errors:
                print(f"[ERR ] {args.file}: {e}", file=sys.stderr)
            raise HiveError("草稿有问题，不转正（先改 drafts/ 里的内容再试）")
        for w in warns:
            log(f"提醒：{w}")
        tid = args.id or next_task_id(h.dir)
        if iter_card_paths(h.dir, tid):
            raise HiveError(f"{tid} 已存在")
        card = {
            "id": tid, "title": data.get("title"), "repo": data.get("repo"),
            "base": data.get("base") or "main", "state": "ready", "owner": None,
            "agent": None, "priority": data.get("priority") or "P1",
            "needs": data.get("needs") or [], "paths": data.get("paths") or [],
            "verify": data.get("verify") or [], "depends_on": data.get("depends_on") or [],
            "fresh": False, "lease_minutes": int(data.get("lease_minutes") or 180),
            "timeout_minutes": int(data.get("timeout_minutes") or 120),
            "created": iso(),
            "max_retries": int(data.get("max_retries") or DEFAULT_MAX_RETRIES),
        }
        write_card(h.dir / "tasks" / f"{tid}.md", card, body)
        src.unlink()  # 草稿转正后撤掉，别在 drafts/ 里留两份
        h.commit_and_push(f"adopt draft {args.file} -> {tid} {card['title']}",
                          [f"tasks/{tid}.md", f"drafts/{args.file}"])
        log(f"草稿 {args.file} 已转为 {tid}")
        print(f"\n=== {tid} 已入队 ===\n下一步：hive dispatch 或 "
              f"hive assign {tid} --agent <name>\n", flush=True)
        return
    # new
    repo = args.repo or "hive"
    tid = next_task_id(h.dir)
    name = args.file or f"{tid}.md"
    if (ddir / name).exists():
        raise HiveError(f"草稿 {name} 已存在")
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / name).write_text(
        DRAFT_TEMPLATE.format(tid=tid, repo=repo, now=iso()), encoding="utf-8")
    h.commit_and_push(f"draft: add {name}", [f"drafts/{name}"])
    log(f"草稿已生成：drafts/{name}")


def cmd_assign(args) -> None:
    Hive(args.dir).cmd_assign(args.task, args.agent)


def cmd_take(args) -> None:
    Hive(args.dir).cmd_take(args.task, args.agent,
                            force=bool(getattr(args, "force", False)),
                            confirm=bool(getattr(args, "yes", False)),
                            force_deps=bool(getattr(args, "force_deps", False)))


def cmd_accept(args) -> None:
    Hive(args.dir).cmd_accept(args.task, args.agent)


def cmd_submit(args) -> int:
    """CLI 入口：默认同步；`--async` 只准备+推送，`--run-job` 是后台进程入口。"""
    h = Hive(args.dir)
    if getattr(args, "run_job", ""):
        return h.run_submit_job(args.run_job)
    if getattr(args, "async_submit", False):
        info = h.submit_async(args.task, note=args.note or "",
                              pr=getattr(args, "pr", False),
                              keep=bool(getattr(args, "keep", True)))
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    return h.cmd_submit(args.task, args.keep, args.note or "",
                        pr=getattr(args, "pr", False)) or 0


def cmd_pr(args) -> int:
    """手动建 PR（worker `--pr` 之外的人工入口）。"""
    try:
        import hive_pr
    except ImportError as exc:  # 缺模块时给出可操作的错误，而不是 traceback
        raise HiveError(
            "找不到 hive_pr.py（PR 自动化需要它和 hive.py 同目录；"
            "老仓库请重新跑一次 `hive init` 或手工拷贝）") from exc
    h = Hive(args.dir)
    tid = args.task
    card = h.card(tid)
    result = h.result_info(tid) or {}
    repo = args.repo_path or h.code_repo(card.get("repo") or "")
    res = hive_pr.create_pr(
        repo, tid, head=args.head or f"task/{tid}",
        base=args.base or (card.get("base") or "main"),
        title=args.title or hive_pr.build_title(tid, card),
        body=args.body or hive_pr.build_body(tid, card, result),
        provider=args.provider, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(hive_pr.format_result(res, tid))
    return 0 if (res.get("url") or res.get("dry_run")) else 1


def cmd_lease(args) -> int:
    """查看/清理本机租约留底（fencing 的第二道防线）。"""
    action = getattr(args, "action", "list") or "list"
    if action == "clear":
        clear_local_lease(args.task or "*")
        log(f"已清掉本机租约留底 {args.task or '（全部）'}")
        return 0
    if action == "show" and not args.task:
        raise HiveError("lease show 需要任务号")
    data = local_leases()
    if args.task:
        only = load_local_lease(args.task)
        data = {args.task: only} if only else {}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if not data:
        print(f"本机没有租约留底（{lease_dir()}）")
        return 0
    print(f"{'任务':<10} {'agent':<16} {'fence':>5} {'lease_id':<10} "
          f"{'lease_until':<22}")
    for tid, rec in data.items():
        print(f"{tid:<10} {str(rec.get('agent') or ''):<16} "
              f"{rec.get('fence', '-'):>5} "
              f"{str(rec.get('lease_id') or '')[:8]:<10} "
              f"{str(rec.get('lease_until') or ''):<22}")
    return 0


def cmd_dispatch(args) -> None:
    Hive(args.dir).cmd_dispatch(
        apply=args.apply, limit=args.limit, only_agent=args.agent,
        as_json=args.json, max_per_repo=args.max_per_repo,
        dry_run=args.dry_run, only_host=args.host)


def mcp_selftest(as_json: bool = False) -> int:
    """`hive mcp --selftest`：打印工具清单 + 可直接粘的 MCP 配置（T-0707）。

    现场：卡面写「调用 MCP 工具 hive_claim」，但 agent 侧 tool_search 查不到任何
    hive 工具，只能猜 CLI。这里让**本机**能自证「工具面到底有哪些、怎么接」：
    工具名 / 版本 / 一行配置片段 / 自检结论，退出码 0 表示这套面是完整的。
    """
    try:
        import mcp_server
    except Exception as exc:  # noqa: BLE001 残缺部署（只拷了 hive.py）
        print(f"[ERR ] 找不到 mcp_server.py：{type(exc).__name__}: {exc}\n"
              f"       修复：把 mcp_server.py / mcp_bridge.py 与 hive.py 放在同一目录，"
              f"或在 MCP 客户端里直接指向完整部署的 `hive mcp`。",
              file=sys.stderr)
        return 1
    tools = [{"name": t.get("name", ""),
              "description": (t.get("description") or "").splitlines()[0][:80]}
             for t in (getattr(mcp_server, "TOOLS", None) or []) if t.get("name")]
    names = [t["name"] for t in tools]
    required = ("hive_claim", "hive_submit", "hive_result")
    missing = [n for n in required if n not in names]
    info = getattr(mcp_server, "SERVER_INFO", {}) or {}
    here = Path(__file__).resolve()
    snippet = {
        "mcpServers": {
            "hive": {
                "command": sys.executable,
                "args": [str(here), "--dir", str(Path.cwd()), "mcp",
                         "--agent", os.environ.get("HIVE_AGENT") or "default"],
            }
        }
    }
    if as_json:
        print(json.dumps({"ok": not missing, "version": info.get("version", VERSION),
                          "required": list(required), "missing": missing,
                          "tools": tools, "config": snippet},
                         ensure_ascii=False, indent=2))
        return 0 if not missing else 1
    print(f"hive mcp selftest  version={info.get('version') or VERSION}  "
          f"tools={len(names)}")
    for t in tools:
        mark = "*" if t["name"] in required else " "
        print(f"  {mark} {t['name']:<18} {t['description']}")
    if missing:
        print(f"[FAIL] 缺少必需工具：{', '.join(missing)} —— "
              f"mcp_server.py 与 hive.py 版本不匹配，升级后再跑", file=sys.stderr)
        return 1
    print("\n接入片段（粘到 MCP 客户端配置里，路径按本机改）：")
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    print("\n说明：CLI 与 MCP 的等价关系见 docs/cli-vs-mcp.md；"
          "CLI 侧 `claim` 只抢锁，还需要 `assign` 才能写 owner。")
    return 0


def cmd_mcp(args) -> int:
    """启动 MCP server（stdio）或 stdio→hived 桥；`--selftest` 只做自检。"""
    if getattr(args, "selftest", False):
        return mcp_selftest(as_json=bool(getattr(args, "json", False)))
    if getattr(args, "connect", False) or getattr(args, "action", None) == "connect":
        import mcp_bridge
        return mcp_bridge.serve_stdio(args.url, args.token)
    import mcp_server
    argv = ["--agent", args.agent, "--role", args.role]
    if args.mcp_dir:
        argv += ["--dir", args.mcp_dir]
    if args.source:
        argv += ["--source", args.source]
    return mcp_server.main(argv)


def cmd_store_sync(args) -> int:
    """`hive store sync`：把本地待同步队列补写进 leader store（一卡一条，幂等）。"""
    hive_dir = Hive(args.dir).dir
    tasks = [t.strip() for t in (getattr(args, "task", None) or []) if t.strip()]
    items = queued_store_results(hive_dir)
    if tasks:
        items = [i for i in items if str(i.get("task") or "") in set(tasks)]
    if not items:
        print(f"store 待同步队列为空：{store_queue_dir(hive_dir)}")
        return 0
    report = flush_store_queue(hive_dir, tasks=tasks,
                               dry_run=bool(getattr(args, "dry_run", False)))
    for tid, ver in report["synced"]:
        print(f"[ OK ] {tid} 已补写进 store（version={ver}）")
    for tid, queued_at in report["kept"]:
        print(f"[DRY ] {tid} 待补写（入队于 {queued_at}）")
    for tid, err in report["failed"]:
        print(f"[WARN] {tid} 补写失败：{err}")
    if getattr(args, "json", False):
        print(json.dumps({"synced": [t for t, _ in report["synced"]],
                          "pending": [t for t, _ in report["kept"]],
                          "failed": [{"task": t, "error": e}
                                     for t, e in report["failed"]]},
                         ensure_ascii=False, indent=2))
    if report["failed"]:
        return 1
    if not getattr(args, "dry_run", False) and report["synced"]:
        print(f"已补写 {len(report['synced'])} 条；队列目录 "
              f"{store_queue_dir(hive_dir)}")
    return 0


def cmd_store(args) -> int:
    if (getattr(args, "action", "status") or "status") == "sync":
        return cmd_store_sync(args)
    from hive_store import Store
    path = store_db_path()
    if not path.exists():
        print(f"store 不存在：{path}（先 hive daemon start --store）")
        return 1
    try:
        s = Store(path, "local")
    except Exception as exc:  # noqa: BLE001
        print(f"store 打不开：{path}: {exc}")
        return 1
    try:
        if getattr(args, "action", "status") == "check":
            rows = s.check()
            print("\n".join(rows))
            return 0 if rows == ["ok"] else 1
        summary = s.summary()
        if getattr(args, "json", False):
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"store {summary['path']}  node={summary['node']}")
            print(f"tasks={summary['tasks']} claims={summary['claims']} "
                  f"results={summary['results']} archive_pending={summary.get('archive_pending', 0)}")
            print(f"commit_seq={summary['commit_seq']} last_seq={summary['last_seq']} "
                  f"compacted_through={summary.get('compacted_through', 0)}")
        return 0
    finally:
        s.close_conn()


def _doctor_fde_group_fallback(root: Path, group: str):
    """T-1500：未合入 T-1495/T-1496 时的兜底（与两卡口径一致的最小实现）。"""
    import hive_fde_brief as brief_mod
    brief = brief_mod.build_brief(root, group)
    codes = set()
    doc_status = str(brief.get("status") or "")
    ev = brief.get("latest_event") or {}
    if doc_status != "signed" or not ev:
        codes.add("no_signature")
    attest = brief.get("attest") or {}
    if attest.get("exists"):
        bad = True
        try:
            ap = root / "discovery" / f"{group}.attest.json"
            raw = json.loads(ap.read_text(encoding="utf-8"))
            attests = raw.get("attests") if isinstance(raw, dict) else None
            revoked = isinstance(attests, list) and any(
                isinstance(a, dict) and a.get("revoked") is True for a in attests)
            import hive_discovery
            r = hive_discovery.attest_verify(root, group)
            bad = bool(revoked or not r.get("ok"))
        except Exception:
            bad = True
        if bad:
            codes.add("attest_invalid")
    contract = brief.get("contract")
    if isinstance(contract, dict) and str(contract.get("status") or "") == "active":
        try:
            end_d = datetime.strptime(str(contract.get("end") or ""), "%Y-%m-%d").date()
            if (end_d - datetime.now().date()).days <= 30:
                codes.add("contract_expiring")
        except ValueError:
            pass
    if ev and str(ev.get("action") or "") in ("sign", "renew"):
        try:
            at_s = str(ev.get("at") or "").replace("Z", "+00:00")
            dt = datetime.fromisoformat(at_s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 86400.0
            if age > 30:
                codes.add("stale_signature")
        except ValueError:
            pass
    if brief.get("pending_demo"):
        codes.add("missing_demo_ref")
    if brief.get("blocked_cards"):
        codes.add("blocked_cards")
    if codes & {"blocked_cards", "attest_invalid"}:
        level = "high"
    elif codes:
        level = "warn"
    else:
        level = "ok"
    # checklist 兜底：8 项全 pass 才 True
    checklist_ok = level == "ok"
    plan = brief.get("plan") or {}
    if not (plan.get("exists") and int(plan.get("change_count") or 0) > 0):
        checklist_ok = False
    if not isinstance(contract, dict):
        checklist_ok = False
    if len(brief.get("tenant") or []) != 1:
        checklist_ok = False
    if not attest.get("exists"):
        checklist_ok = False
    cards_stats = brief.get("cards") or {}
    if int(cards_stats.get("done") or 0) <= 0:
        checklist_ok = False
    cards = brief_mod._cards_for_group(root, group)
    vcards = [c for c in cards
              if str(c.get("series_role") or "").strip().lower() == "verify"]
    if not vcards or any(str(c.get("state") or "").strip().lower() != "done"
                         for c in vcards):
        checklist_ok = False
    return checklist_ok, level


def build_doctor_fde_report(root: Path) -> dict:
    """T-1500：hive doctor --fde 摘要（fde.doctor/v1）；优先复用 T-1495/T-1496。"""
    root_p = Path(root).expanduser().resolve()
    if hive_fde_brief is not None:
        groups = hive_fde_brief.list_brief_groups(root_p)
    else:
        ddir = root_p / "discovery"
        groups = sorted(p.stem for p in ddir.glob("*.md")
                        if p.is_file() and not p.name.startswith("_")) if ddir.is_dir() else []
    out = []
    for g in groups:
        checklist_ok = None
        risk_level = None
        if hive_fde_checklist is not None:
            try:
                checklist_ok = bool(hive_fde_checklist.build_checklist(root_p, g).get("ok"))
            except Exception:
                checklist_ok = None
        if hive_fde_risk is not None:
            try:
                rep = hive_fde_risk.build_risk_report(root_p, only_group=g)
                gs = rep.get("groups") or []
                risk_level = gs[0]["level"] if gs else "ok"
            except Exception:
                risk_level = None
        if checklist_ok is None or risk_level is None:
            fb_ok, fb_level = _doctor_fde_group_fallback(root_p, g)
            if checklist_ok is None:
                checklist_ok = fb_ok
            if risk_level is None:
                risk_level = fb_level
        out.append({"series": g, "checklist_ok": bool(checklist_ok),
                    "risk_level": str(risk_level)})
    return {"schema": "fde.doctor/v1", "groups": out}


def cmd_doctor(args) -> None:
    if getattr(args, "fde", False):
        h = Hive(args.dir)
        try:
            report = build_doctor_fde_report(h.dir)
        except Exception as exc:
            raise HiveError(f"doctor --fde 失败：{exc}") from exc
        if getattr(args, "json", False):
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            groups = report.get("groups") or []
            if not groups:
                print("[FDE] 无正式 Discovery 文档组")
            for g in groups:
                ok = g.get("checklist_ok") and g.get("risk_level") == "ok"
                print(f"[FDE] {'OK  ' if ok else 'FAIL'} {g.get('series')} · "
                      f"checklist={'ok' if g.get('checklist_ok') else 'fail'} · "
                      f"risk={g.get('risk_level')}")
        bad = any(not g.get("checklist_ok") or g.get("risk_level") != "ok"
                  for g in report.get("groups") or [])
        if bad:
            sys.exit(1)
        return
    if not Hive(args.dir).cmd_doctor():
        sys.exit(1)


def cmd_repair(args) -> None:
    Hive(args.dir).cmd_repair(apply=bool(getattr(args, "apply", False)))


def cmd_upgrade(args) -> int:
    return Hive(args.dir).cmd_upgrade(
        action=getattr(args, "action", "status") or "status",
        yes=bool(getattr(args, "yes", False)),
        notes=getattr(args, "notes", "") or "",
        as_json=bool(getattr(args, "json", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        nodes=getattr(args, "node", None) or None,
        restart=bool(getattr(args, "restart", False)))


def cmd_digest(args) -> None:
    Hive(args.dir).cmd_digest(days=args.days, out=args.out or "",
                              as_json=args.json)


def cmd_stats(args) -> None:
    Hive(args.dir).cmd_stats(args.json, args.days)


# --------------------------------------------------------------------------- #
# hive chat：跨机留言（看板那个聊天框的命令行/MCP 同一份数据）
# --------------------------------------------------------------------------- #
CHAT_SCOPES = ("hall",)  # 说明用；实际频道是 hall / task:T-xxxx / agent:名字


def chat_scope_or_raise(scope: str, task: str = "", agent: str = "") -> str:
    """把 --task / --agent / --scope 收敛成一个频道名。"""
    if task:
        tid = task.strip()
        if not re.match(r"^T-\d{3,6}$", tid):
            raise HiveError(f"任务号不合法: {task}")
        return f"task:{tid}"
    if agent:
        name = agent.strip()
        if not re.match(r"^[A-Za-z0-9._-]{1,64}$", name):
            raise HiveError(f"agent 名不合法: {agent}")
        return f"agent:{name}"
    s = (scope or "hall").strip()
    if s in ("hall", ""):
        return "hall"
    if re.match(r"^(task:T-\d{3,6}|agent:[A-Za-z0-9._-]{1,64})$", s):
        return s
    raise HiveError(f"频道不合法: {scope}（可用 hall / task:T-0231 / agent:名字）")


def chat_cluster_post(text: str, scope: str, kind: str, sender: str,
                      timeout: float = 3.0):
    payload = {"text": text, "scope": scope, "kind": kind}
    if sender:
        payload["from"] = sender
    code, data = _cluster_http("POST", "chat", payload, timeout=timeout)
    return code, data


def chat_cluster_list(since: float = 0.0, scope: str = "", limit: int = 100,
                      timeout: float = 3.0):
    q = f"chat?since={float(since):.6f}&limit={int(limit)}"
    if scope:
        from urllib.parse import quote as _quote
        q += "&scope=" + _quote(scope, safe="")
    code, data = _cluster_http("GET", q, timeout=timeout)
    return code, data


def _chat_print(msgs, as_json: bool) -> None:
    if as_json:
        print(json.dumps(msgs, ensure_ascii=False, indent=2))
        return
    if not msgs:
        print("（没有留言）")
        return
    for m in msgs:
        ts = str(m.get("ts") or "")
        stamp = ts[11:16] if len(ts) >= 16 else ts
        kind = m.get("kind") or "note"
        mark = {"question": "问", "answer": "答"}.get(kind, "·")
        scope = str(m.get("scope") or "hall")
        where = "" if scope == "hall" else f" [{scope}]"
        who = m.get("from") or "匿名"
        node = m.get("node_name") or ""
        print(f"{stamp} {mark} {who}{('@' + node) if node else ''}{where}: "
              f"{m.get('text') or ''}")


def cmd_chat(args) -> None:
    action = getattr(args, "chat_action", None) or "list"
    scope = chat_scope_or_raise(getattr(args, "scope", "") or "",
                                 getattr(args, "task", "") or "",
                                 getattr(args, "agent", "") or "")
    if action == "post":
        text = args.text
        if not text and getattr(args, "file", None):
            text = Path(args.file).expanduser().read_text(encoding="utf-8")
        if not text or not text.strip():
            raise HiveError("内容为空：给一段文本，或用 --file 指定文件")
        sender = args.sender or os.environ.get("HIVE_AGENT") or "human:cli"
        code, data = chat_cluster_post(text.strip(), scope, args.kind, sender)
        if code != 200 or not isinstance(data, dict) or not data.get("ok"):
            err = (data or {}).get("error") if isinstance(data, dict) else None
            raise HiveError(
                "发不出去：%s（集群没起？看板那边也能发：hive dash）"
                % (err or f"HTTP {code}"))
        msg = data.get("message") or {}
        if args.json:
            print(json.dumps(msg, ensure_ascii=False, indent=2))
        else:
            print(f"已发到 {scope}：{msg.get('text', '')[:60]}")
        return

    if action == "list":
        code, data = chat_cluster_list(getattr(args, "since", 0.0) or 0.0,
                                       "" if args.all else scope,
                                       getattr(args, "limit", 50) or 50)
        if code != 200 or not isinstance(data, dict):
            raise HiveError("读不到留言：集群没起（hive cluster serve）")
        msgs = data.get("messages") or []
        if getattr(args, "unread", False):
            # 「未读」= 比本地记录的水位新。水位写在 ~/.hive/chat-seen.json，
            # 每台机器各自记，互不干扰。
            seen = chat_seen_get(scope)
            msgs = [m for m in msgs if float(m.get("epoch") or 0) > seen]
        _chat_print(msgs, args.json)
        if getattr(args, "mark_read", False) and msgs:
            chat_seen_set(scope, max(float(m.get("epoch") or 0) for m in msgs))
        return

    if action == "wait":
        # 长轮询：agent 干到一半想知道「有人给我留话了吗」，用它比反复 list 省事。
        # 基线 = 开始等的那一刻的最新一条（或 --since 明确给的）：
        #   「等新消息」只看等的时候之后到的，别把历史积压当成刚有人说话。
        #   积压用 `hive chat list --unread` 拿。
        timeout = float(getattr(args, "timeout", 120) or 120)
        since = float(getattr(args, "since", 0.0) or 0.0)
        if not since:
            _, head = chat_cluster_list(0.0, "" if args.all else scope, 1)
            since = float((head or {}).get("last_epoch") or 0.0) if isinstance(
                head, dict) else 0.0
        deadline = time.time() + timeout
        while True:
            code, data = chat_cluster_list(since, "" if args.all else scope, 50)
            if code == 200 and isinstance(data, dict):
                msgs = data.get("messages") or []
                if msgs:
                    _chat_print(msgs, args.json)
                    chat_seen_set(scope, max(float(m.get("epoch") or 0) for m in msgs))
                    return
            if time.time() >= deadline:
                if not args.json:
                    print(f"（{int(timeout)} 秒内没有新留言）")
                return
            time.sleep(2.0)

    raise HiveError(f"未知的 chat 动作: {action}")


def chat_seen_path() -> Path:
    return Path(os.environ.get("HIVE_CHAT_SEEN")
                or (DEFAULT_STATE / "chat-seen.json")).expanduser()


def chat_notes_for_task(tid: str, limit: int = 10) -> list[dict]:
    """取某张卡的留言（最近 limit 条）。集群没起就返回空表，绝不抛。"""
    if not tid:
        return []
    try:
        code, data = chat_cluster_list(0.0, f"task:{tid}", limit, timeout=1.2)
    except Exception:  # noqa: BLE001  留言是增强，不能拖累领卡/渲染
        return []
    if code != 200 or not isinstance(data, dict):
        return []
    msgs = data.get("messages") or []
    return [m for m in msgs if isinstance(m, dict)]


def render_chat_notes(msgs: list[dict], title: str = "这张卡的留言") -> str:
    """把留言渲染成 markdown 片段，拼到派发提示词/交接文件里。"""
    if not msgs:
        return ""
    out = [f"\n## {title}（{len(msgs)} 条，来自 hive 看板的「讨论」）\n",
           "> 有人在这张卡上留过话。先看完再动手；有疑问也用 "
           "`hive chat post --task <任务号>` 或 MCP 的 hive_chat_post 回一句。\n"]
    for m in msgs:
        ts = str(m.get("ts") or "")
        stamp = ts[11:16] if len(ts) >= 16 else ts
        kind = {"question": "提问", "answer": "回答"}.get(str(m.get("kind") or ""), "说明")
        out.append(f"- **{stamp} {m.get('from') or '匿名'}（{kind}）**："
                   f"{m.get('text') or ''}")
    return "\n".join(out) + "\n"



def chat_seen_get(scope: str) -> float:
    try:
        data = json.loads(chat_seen_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0
    try:
        return float((data or {}).get(scope) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def chat_seen_set(scope: str, epoch: float) -> None:
    path = chat_seen_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[scope] = float(epoch)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except OSError:
        pass



def cmd_block(args) -> None:
    Hive(args.dir).cmd_block(args.task, args.reason or "", who="controller")


def cmd_unblock(args) -> None:
    Hive(args.dir).cmd_unblock(args.task, args.reason or "", who="controller")


# --------------------------------------------------------------------------- #
# 辩论卡型与轮次调度（T-0817）
# --------------------------------------------------------------------------- #
# 这里只做调度：卡能被声明成辩论卡、按角色顺序推轮次、把调度态记在卡面。
# 不做裁决（归人）、不发事件、不写 results/<tid>/debate.jsonl（T-0818 独占）、
# 不碰 claim/lease/land 任何路径。
#
# 辩论态一律写独立字段（debate_state / debate_round / ...），**不进 state**：
# 既有监听器、看板、dispatch 都按 state 判活，混进一个新的 debating 态会被
# 当成未知状态处理。默认关闭：HIVE_DEBATE 不为真值时 `hive debate *` 直接
# 拒绝，卡面与没有这个功能时逐字相同。

DEBATE_ENV = "HIVE_DEBATE"
DEBATE_ROLES = ("proposer", "challenger", "synthesizer", "judge")
# 推轮次时只数发言角色：judge 是裁决位，归人，不开轮。
DEBATE_SPEAKING_ROLES = ("proposer", "challenger", "synthesizer")
DEBATE_STATES = ("ready", "debating", "judged", "blocked")
DEBATE_REF_PREFIXES = ("commit:", "test:", "fixture:")


def debate_enabled() -> bool:
    """HIVE_DEBATE 开关（默认关）。只认显式真值，拼错等于没开。"""
    return (os.environ.get(DEBATE_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def _vtuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def debate_min_version() -> str:
    """辩论卡型所需的最低 hive 版本（协调仓 release.json 的 debate_min_version）。

    给 T-0818 判兼容用：hiveteam 在投影辩论事件前先比这个值。
    读不到/坏了就回落到当前 VERSION —— 能跑这份代码就说明版本够。
    """
    try:
        rel = json.loads((Path(__file__).resolve().parent / RELEASE_FILE)
                         .read_text(encoding="utf-8"))
        need = str(rel.get("debate_min_version") or "").strip()
    except (OSError, ValueError):
        need = ""
    return need or VERSION


def debate_version_gate() -> None:
    """版本不够就明确拒绝并给出所需版本，不做「旧版本静默兼容」。"""
    need = debate_min_version()
    if _vtuple(VERSION) < _vtuple(need):
        raise HiveError(f"辩论卡型需要 hive >= {need}，当前 {VERSION}；"
                        "请先关掉本功能或升级 hive 再试")


def debate_spec(card: dict, tid: str) -> tuple:
    """取卡面的 debate 块并校验，返回 (块, 角色顺序)。"""
    block = card.get("debate")
    if not isinstance(block, dict) or not block:
        raise HiveError(f"{tid} 不是辩论卡：卡面没有 debate 块"
                        "（需要 roles / max_rounds / require_evidence）")
    roles = [r.strip() for r in str(block.get("roles") or "").split(",") if r.strip()]
    if not roles:
        raise HiveError(f"{tid} 的 debate.roles 为空，不知道该按谁的顺序推轮次")
    unknown = [r for r in roles if r not in DEBATE_ROLES]
    if unknown:
        raise HiveError(f"{tid} 的 debate.roles 含未知角色 {unknown}"
                        f"（合法值：{', '.join(DEBATE_ROLES)}）")
    return block, roles


def debate_state(card: dict) -> str:
    return str(card.get("debate_state") or "ready")


def _debate_save(hive, tid: str, card: dict, msg: str) -> None:
    hive.save_card(card)
    # 协调仓没有 origin（测试仓/离线副本）就只写本地卡面：辩论是调度态，
    # 不值得为了一次收口失败把合法推进判成错误。
    if git(["remote", "get-url", "origin"], hive.dir, check=False).returncode == 0:
        hive.commit_and_push(msg, hive._card_commit_paths(tid))
    else:
        log(f"{tid}: 辩论态已写卡面（协调仓没有 origin，未收口）")


def _debate_blocked(hive, tid: str, card: dict, reason: str) -> None:
    card["debate_state"] = "blocked"
    card["debate_blocked_reason"] = reason
    _debate_save(hive, tid, card, f"debate blocked {tid}: {reason}")
    print(f"{tid}: 辩论卡进 blocked —— {reason}")


def cmd_debate_open(hive, args) -> None:
    tid = args.task
    card = hive.card(tid)
    block, roles = debate_spec(card, tid)
    state = debate_state(card)
    if state == "debating":
        raise HiveError(f"{tid} 已在辩论中（第 {card.get('debate_round')} 轮）；"
                        f"要重开先 hive debate close {tid}")
    if state == "judged":
        raise HiveError(f"{tid} 已裁决（{card.get('debate_verdict') or '无说明'}）；"
                        "裁决不可重开，换一张卡")
    speakers = {}
    for r in DEBATE_ROLES:
        name = (getattr(args, r, "") or "").strip()
        if name:
            speakers[r] = name
    # judge 是裁决位、归人，可以空缺；发言角色缺一个就打不开。
    missing = [r for r in roles if r in DEBATE_SPEAKING_ROLES and r not in speakers]
    if missing:
        _debate_blocked(hive, tid, card,
                        f"缺角色：{', '.join(missing)}"
                        f"（补 {' '.join('--' + r for r in missing)} 后重开）")
        return
    # blocked → open 是「补齐后续跑」：不动已有轮次与发言记录。
    card["debate_state"] = "debating"
    card["debate_round"] = int(card.get("debate_round") or 0) or 1
    card["debate_speakers"] = ";".join(f"{r}={speakers[r]}" for r in roles if r in speakers)
    card.pop("debate_blocked_reason", None)
    _debate_save(hive, tid, card,
                 f"debate open {tid}: 第 {card['debate_round']} 轮，角色 {card['debate_speakers']}")
    print(f"{tid}: 辩论开始（第 {card['debate_round']} 轮；"
          f"max_rounds={block.get('max_rounds') or 5}；"
          f"角色 {card['debate_speakers']}）")


def cmd_debate_say(hive, args) -> None:
    """一次发言 = 一条调度记录。不签名、不发事件、不判对错。"""
    tid = args.task
    card = hive.card(tid)
    block, roles = debate_spec(card, tid)
    if debate_state(card) != "debating":
        raise HiveError(f"{tid} 的状态是 {debate_state(card)}，不在辩论中；"
                        f"先 hive debate open {tid}")
    role = (args.role or "").strip()
    if role not in roles:
        raise HiveError(f"{tid} 没有角色 {role!r}（卡面 roles：{', '.join(roles)}）")
    if role not in DEBATE_SPEAKING_ROLES:
        raise HiveError(f"{tid}: {role} 不是发言角色（{'/'.join(DEBATE_SPEAKING_ROLES)}）；"
                        "裁决用 hive debate close --role " + role)
    cur = int(card.get("debate_round") or 1)
    want = int(args.round or 0) or cur
    if want != cur:
        raise HiveError(f"{tid} 当前是第 {cur} 轮，收到第 {want} 轮的发言"
                        "（轮次乱序，这次 say 被拒绝）")
    logs = card.get("debate_log")
    logs = logs if isinstance(logs, list) else []
    if any(e.startswith(f"r{cur}|{role}|") for e in logs):
        raise HiveError(f"{tid} 第 {cur} 轮的 {role} 已经发过言了，一张卡一轮一角色只说一次")
    max_rounds = int(block.get("max_rounds") or 5)
    if cur > max_rounds:
        _debate_blocked(hive, tid, card, f"超出 max_rounds={max_rounds}（已到第 {cur} 轮）")
        return
    claims = [c.strip() for c in (args.claims or "").split(",") if c.strip()]
    refs = [r.strip() for r in (args.refs or "").split(",") if r.strip()]
    budget = int(block.get("max_chars") or 0)
    total = sum(len(x) for x in claims) + sum(len(x) for x in refs)
    if budget and total > budget:
        _debate_blocked(hive, tid, card, f"预算超限：{total} 字 > max_chars={budget}")
        return
    if block.get("require_evidence", True) is not False and not refs:
        _debate_blocked(hive, tid, card,
                        f"{role} 的发言没有引用（require_evidence: true，"
                        f"引用前缀 {'/'.join(DEBATE_REF_PREFIXES)}）")
        return
    bad = [r for r in refs if not r.startswith(DEBATE_REF_PREFIXES)]
    if bad:
        _debate_blocked(hive, tid, card,
                        f"引用非法：{bad}（合法前缀 {'/'.join(DEBATE_REF_PREFIXES)}）")
        return
    logs.append(f"r{cur}|{role}|{','.join(claims)}|{','.join(refs)}")
    card["debate_log"] = logs
    spoke = {e.split("|")[1] for e in logs if e.startswith(f"r{cur}|")}
    needed = [r for r in roles if r in DEBATE_SPEAKING_ROLES]
    if needed and all(r in spoke for r in needed):
        card["debate_round"] = cur + 1
    _debate_save(hive, tid, card,
                 f"debate say {tid} r{cur} {role}: {','.join(claims) or '(无主张)'}")
    nxt = card.get("debate_round")
    extra = f"，进第 {nxt} 轮" if nxt != cur else "，本轮还没齐"
    print(f"{tid}: 记下第 {cur} 轮 {role} 的发言{extra}")


def cmd_debate_close(hive, args) -> None:
    tid = args.task
    card = hive.card(tid)
    debate_spec(card, tid)
    if debate_state(card) != "debating":
        raise HiveError(f"{tid} 的状态是 {debate_state(card)}，不在辩论中；只有 debating 才能裁决")
    reason = (args.reason or "").strip()
    if not reason:
        raise HiveError(f"{tid}: 裁决定论必须写 --reason（裁决归人，hive 只记录）")
    who = (args.role or "controller").strip()
    card["debate_state"] = "judged"
    card["debate_verdict"] = f"{iso()} by {who}: {reason}"
    _debate_save(hive, tid, card, f"debate close {tid} by {who}: {reason}")
    print(f"{tid}: 已裁决 —— {card['debate_verdict']}")


def cmd_debate(args) -> None:
    if not debate_enabled():
        raise HiveError(f"辩论功能默认关闭：设置 {DEBATE_ENV}=1（true/yes/on 亦可）后"
                        f"再用 hive debate（需要 hive >= {debate_min_version()}）")
    debate_version_gate()
    hive = Hive(args.dir)
    handlers = {"open": cmd_debate_open, "say": cmd_debate_say,
                "close": cmd_debate_close}
    handlers[args.action](hive, args)


def cmd_close(args) -> None:
    done = None
    if getattr(args, "as_done", False):
        done = True
    elif getattr(args, "as_cancelled", False):
        done = False
    Hive(args.dir).cmd_close(args.task, args.note or "", done=done)


def cmd_reopen(args) -> None:
    Hive(args.dir).cmd_reopen(args.task, args.reason or "", who="controller")


def cmd_land(args) -> None:
    Hive(args.dir).cmd_land(
        tid=getattr(args, "task", None), apply=args.apply,
        note=args.note or "", all_tasks=args.all, as_json=args.json,
        remote=getattr(args, "remote", None) or None)


def cmd_workspace(args) -> None:
    """T-1609：hive workspace status [--json]"""
    if hive_workspace is None:
        raise HiveError("找不到 hive_workspace.py（workspace 命令需要它和 hive.py 同目录）")
    action = getattr(args, "action", None) or "status"
    if action != "status":
        raise HiveError(f"不支持的 workspace 子命令: {action}（可用：status）")
    st = hive_workspace.detect(args.dir)
    if getattr(args, "json", False):
        print(json.dumps(st, ensure_ascii=False, indent=2))
    else:
        print(hive_workspace.report_text(st))


def cmd_status(args) -> None:
    Hive(args.dir).cmd_status(
        args.json, args.board, summary=args.summary,
        include_archived=args.include_archived,
        sync_health_only=bool(getattr(args, "sync_health", False)),
        agent=getattr(args, "agent", None),
        fast=bool(getattr(args, "fast", False)),
        profile=bool(getattr(args, "profile", False)),
        refresh_cache=bool(getattr(args, "refresh_cache", False)),
        tenant=getattr(args, "tenant", None))
    # 看板地址只在人类可读输出里追加一行：--json 必须保持「顶层是数组」，
    # app.js 与既有脚本都对 Array.isArray 硬校验，多一个对象就整页白屏。
    # 想拿顶层对象形态（sync_health / local_stale）请显式加 --sync-health。
    if not args.json and not getattr(args, "refresh_cache", False):
        print(dashboard_status_line())


def cmd_archive(args) -> None:
    """`hive archive`：转发给 hive_archive（默认 dry-run，`--apply` 才动文件）。

    只是把参数翻一遍，归档逻辑全部在 hive_archive.py 里——这样脚本单独跑
    （`python hive_archive.py --dir .`）与走 `hive archive` 行为逐字一致。
    """
    import hive_archive

    argv = ["--dir", str(args.dir)]
    if args.days is not None:
        argv += ["--days", str(args.days)]
    if args.apply:
        argv += ["--apply"]
    if args.restore:
        argv += ["--restore", str(args.restore)]
    if getattr(args, "ids", ""):
        argv += ["--ids", str(args.ids)]
    if args.json:
        argv += ["--json"]
    sys.exit(hive_archive.main(argv))


def cmd_top(args) -> int:
    """`hive top`：常驻终端视图。实现全在 hive_tui.py（纯标准库，只读）。"""
    try:
        import hive_tui
    except ImportError as exc:
        raise HiveError(
            "找不到 hive_tui.py；它是 `hive top` 的实现，请确认它和 hive.py "
            "在同一目录") from exc
    return hive_tui.run(args)


def cmd_gc(args) -> None:
    Hive(args.dir).cmd_gc(args.minutes)


def cmd_watchdog(args) -> None:
    Hive(args.dir).cmd_watchdog(minutes=args.minutes, apply=args.apply,
                                as_json=args.json, orphan_grace=args.orphan_grace)


def cmd_orchestrate(args) -> None:
    Hive(args.dir).cmd_orchestrate(
        interval=args.interval, once=args.once,
        iterations=args.iterations,
        dispatch=not args.no_dispatch, watchdog=not args.no_watchdog,
        land=not args.no_land, doctor=not args.no_doctor,
        sync=not args.no_sync,
        dispatch_limit=args.dispatch_limit, max_land=args.max_land,
        watchdog_minutes=args.watchdog_minutes, orphan_grace=args.orphan_grace,
        stop_file=args.stop_file, as_json=args.json)


def cmd_sync_repos(args) -> None:
    Hive(args.dir).cmd_sync_repos(repo=args.repo, as_json=args.json,
                                  prompt=not getattr(args, "no_prompt", False))


def cmd_autoupdate(args) -> int:
    """自愈式自动更新的 CLI 入口。

    退出码契约（cron / 外部 agent 依赖它，别改语义）：
      0 = 已最新或已同步；2 = 需要人或 agent 介入（blocked）；1 = 出错。
    注意返回 int：main() 只在拿到 int 时才把它当退出码。
    """
    if _autoupdate is None:
        print("错误: 缺少 hive_autoupdate.py（残缺部署），无法自动更新",
              file=sys.stderr)
        return 1
    if args.install_cron or args.uninstall_cron:
        res = (_autoupdate.install_cron(Path(args.dir),
                                        every_min=args.every_min,
                                        dry_run=bool(args.dry_run))
               if args.install_cron else
               _autoupdate.uninstall_cron(dry_run=bool(args.dry_run)))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            if args.install_cron:
                print("[hive] 已装 autoupdate 定时任务（每 %d 分钟）：%s"
                      % (args.every_min, res.get("line", "")))
                print("[hive] 先手动跑一次验证：hive autoupdate --restart")
            else:
                print("[hive] 已删除 autoupdate 定时任务")
        else:
            print("错误: %s" % (res.get("reason") or "crontab 不可用"),
                  file=sys.stderr)
        return 0 if res.get("ok") else 1
    if args.status:
        st = _autoupdate.read_state()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        elif st:
            print(_autoupdate.summary_text(st))
        else:
            print("还没有 autoupdate 记录（先跑一次 hive autoupdate）")
        return 0
    res = _autoupdate.run(Path(args.dir), restart=bool(args.restart),
                          dry_run=bool(args.dry_run))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(_autoupdate.summary_text(res))
    return int(res.get("exit_code") or 0)


def cmd_llm(args) -> None:
    from llm_controller import run_llm
    run_llm(args)


def cmd_audit(args) -> None:
    Hive(args.dir).cmd_audit(tid=args.task, all_cards=args.all, as_json=args.json)


def cmd_prune(args) -> None:
    Hive(args.dir).cmd_prune(args.repo, args.apply,
                             coord=bool(getattr(args, "coord", False)))


def cmd_retry(args) -> None:
    Hive(args.dir).cmd_retry(args.task, args.agent, args.fresh)


def cmd_unassign(args) -> None:
    Hive(args.dir).cmd_unassign(args.task, args.reason or "", who="controller")


def cmd_bounce(args) -> None:
    Hive(args.dir).cmd_bounce(args.task, args.reason or "",
                              agent=args.agent or "",
                              who="controller" if args.controller else "")


def cmd_shelve(args) -> None:
    Hive(args.dir).cmd_shelve(args.task, args.reason or "", who="controller")


def cmd_unshelve(args) -> None:
    new_tid = Hive(args.dir).cmd_unshelve(
        args.task, args.reason or "", who="controller",
        spawn_new=args.spawn_new, title=args.title or "")
    if args.spawn_new:
        print(f"NEW_TASK={new_tid}")


def cmd_prompt(args) -> None:
    tid = args.task or args.task_flag
    if not tid:
        raise HiveError("prompt 需要任务号（位置参数或 --task）")
    Hive(args.dir).cmd_prompt(tid, agent=args.agent, fmt=args.format, clip=args.clip)


def cmd_dispatch_mark(args) -> None:
    tid = args.task or args.task_flag
    if not tid:
        raise HiveError("dispatch-mark 需要任务号（位置参数或 --task）")
    Hive(args.dir).cmd_dispatch_mark(tid, agent=args.agent, clear=args.clear)


def cmd_result(args) -> None:
    h = Hive(args.dir)
    h.fetch()
    res = h.result_info(args.task)
    if not res:
        raise HiveError(f"{args.task} 还没有结果")
    verdict = _verify_verdict(res.get("verify") or [])
    res["verify_strength"] = verdict["verdict"]
    res["verify_entries"] = verdict["verify"]
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"{res['task']}  {res['status']}  by {res['agent']}  ({res['duration_s']}s)")
        print(f"branch: {res.get('branch')}  head: {res.get('head')}")
        print(f"验收强度: {verdict['verdict']}")
        amended = res.get("paths_amended") or {}
        if amended:
            print(f"paths 变更（相对创建时）: +{amended.get('added') or '[]'} "
                  f"-{amended.get('removed') or '[]'}  "
                  f"({amended.get('at') or '-'} by {amended.get('by') or '-'})")
        if res.get("outside_allow_used"):
            print("越界放行（卡面 allow_outside_paths）: "
                  + ", ".join(res["outside_allow_used"]))
        for e in verdict["verify"]:
            env = e.get("env_error") or {}
            mark = f"  ⚠ {env['kind']}: {env['reason']}" if env else ""
            print(f"  [{e['code']}] ({e['strength']}) {e['cmd']}{mark}")
        if verdict["verdict"] == "weak-pass":
            print("  ! 只有弱验收（grep/test -f 之类），成果没有被真正执行验证")
        if verdict["verdict"] == "env-blocked":
            print("  ! 验收命令在本机不可执行（环境/平台不匹配），结果仍按 failed 归档，"
                  "未自动判绿")
            print("  ! " + _ENV_HINT)
        fk = result_failure_kind(res)
        if not fk and res.get("status") == "failed":
            print("  ! 失败原因不是环境签名；按产物失败排查 verify 输出")
        print("-" * 60)
        print(res.get("summary", ""))


def cmd_claim(args) -> None:
    w = Worker(args.dir, args.agent)
    # 显式人工领取：允许跨项目，但要打告警；自动 work 循环仍受项目闸门约束。
    okc = w.claim(args.task, project_check=False,
                  force_deps=bool(getattr(args, 'force_deps', False)),
                  manual=True)
    if not okc:
        failure = getattr(w, "last_claim_error", None)
        if isinstance(failure, StoreCallError):
            log(failure.describe(args.task))
        else:
            log(f"{args.task} 领取失败")
    if okc:
        # CLI 的 claim 只抢租约、不写卡面 owner；而 submit 要求 owner 存在。
        # MCP 的 hive_claim 已在 T-0147 改成「先抢锁后 assign」，CLI 这条路还没跟上，
        # 先给出明确提示，免得领完卡提交时报「没有 owner」一头雾水（T-0160 实测踩到）。
        log(f"{args.task} 租约已到手。注意：CLI claim 只抢锁不写 owner，"
            f"提交前需 `hive assign {args.task} --agent {args.agent}`；"
            f"或直接用 `hive take {args.task} --agent {args.agent}`（它会顺带备好 worktree）")
    sys.exit(0 if okc else 1)


def cmd_work(args) -> None:
    # worker 是那台机器上的常驻执行者；默认顺手把本机集群带起来，其他机器才能
    # 实时看到这台机器的进度/租约。集群起不来不影响 worker（--no-cluster 可关）。
    if not getattr(args, "no_cluster", False):
        cluster_ensure(args.dir)
    w = Worker(args.dir, args.agent, keep_worktree=args.keep, hive_state=args.state_dir,
               max_concurrency=args.max_concurrency, open_pr=getattr(args, "pr", False),
               no_cluster=getattr(args, "no_cluster", False))
    w.loop(once=args.once, interval=args.interval)


def cmd_ports(args) -> int:
    """显示/体检 hive 的端口规划（默认值只在 hive_ports.py 定义一次）。"""
    try:
        import hive_ports
    except ImportError as exc:
        raise HiveError(
            "找不到 hive_ports.py；它是端口默认值的唯一来源，"
            "请确认它和 hive.py 在同一目录") from exc
    plan = hive_ports.port_plan()
    if getattr(args, "json", False):
        payload = {"plan": plan, "external": hive_ports.external_ports()}
        if getattr(args, "check", False):
            payload["check"] = hive_ports.check_ports(
                getattr(args, "host", None) or "127.0.0.1")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(hive_ports.format_plan(plan))
    if getattr(args, "check", False):
        print("\n本地占用检查：")
        for row in hive_ports.check_ports(getattr(args, "host", None) or "127.0.0.1"):
            tag = "空闲" if row["free"] else "被占用"
            print(f"  {row['key']:<11} {row['port']:<6} {row['protocol']:<4} {tag}"
                  + (f"（{row['error']}）" if row["error"] else ""))
    return 0


def _tool_repo_staleness() -> dict:
    """检查**正在运行的这份 hive.py 自身**是否落后于远端主线。

    2026-11-24 的教训：四个坑（线程池泄漏、PIPE 挂死、ahead 空转、pid 判活）
    改好、测过、写了文档，但改动停在别的工作区没 commit；实际起集群的那份
    代码还是旧的，于是文档说「已修」、现场继续 MemoryError。靠人记「改完要
    重启/要更新」是记不住的 —— 让启动本身说话。

    返回 ``{"state": ..., "behind": n, "detail": str}``，state 取值：
      * ``unknown``：不在 git 仓里 / 没有 origin / 探测失败（静默放行）
      * ``current``：HEAD 与远端一致，或本地领先（自己就是最新的）
      * ``behind`` ：远端有本地没有的提交 —— 该更新了

    绝不在启动路径上做 fetch：那会把 SSH/凭据/网络的等待塞进启动。这里只用
    本地已有的远端跟踪引用（refs/remotes/origin/*）判断，快、离线也安全。
    """
    here = Path(__file__).resolve().parent
    try:
        if git(["rev-parse", "--git-dir"], here, check=False).returncode != 0:
            return {"state": "unknown", "behind": 0, "detail": "不是 git 工作区"}
        head = rev_parse(here, "HEAD") or ""
        if not head:
            return {"state": "unknown", "behind": 0, "detail": "取不到 HEAD"}
        # 优先比 origin/main，其次 origin/master；都没有就无从判断。
        remote_ref, remote_sha = "", ""
        for cand in ("origin/main", "origin/master"):
            p = git(["rev-parse", "--verify", "--quiet", cand], here, check=False)
            if p.returncode == 0 and (p.stdout or "").strip():
                remote_ref, remote_sha = cand, p.stdout.strip()
                break
        if not remote_sha:
            return {"state": "unknown", "behind": 0,
                    "detail": "没有 origin/main 或 origin/master 本地引用"}
        if head == remote_sha:
            return {"state": "current", "behind": 0, "detail": "与远端一致"}
        # 本地是远端祖先 → 落后；否则（分叉或领先）不劝人更新。
        anc = git(["merge-base", "--is-ancestor", head, remote_sha], here,
                  check=False)
        if anc.returncode != 0:
            return {"state": "current", "behind": 0,
                    "detail": f"本地与 {remote_ref} 分叉或领先，不动它"}
        cnt = git(["rev-list", "--count", f"{head}..{remote_sha}"], here,
                  check=False)
        try:
            behind = int((cnt.stdout or "0").strip() or 0)
        except ValueError:
            behind = 0
        if behind <= 0:
            return {"state": "current", "behind": 0, "detail": "与远端一致"}
        return {"state": "behind", "behind": behind,
                "detail": f"落后 {remote_ref} {behind} 个提交"}
    except Exception as exc:        # noqa: BLE001 —— 自检绝不能挡住启动
        return {"state": "unknown", "behind": 0,
                "detail": f"{type(exc).__name__}: {exc}"}


def _warn_if_tool_repo_behind() -> None:
    """落后就大声说，并给出确切的下一步；`HIVE_SKIP_VERSION_GATE=1` 可闭嘴。"""
    if os.environ.get("HIVE_SKIP_VERSION_GATE", "").lower() in ("1", "true", "yes", "on"):
        return
    st = _tool_repo_staleness()
    if st.get("state") != "behind":
        return
    here = Path(__file__).resolve().parent
    print(f"⚠ 正在运行的 hive 落后远端 {st.get('behind')} 个提交（{st.get('detail')}）。",
          file=sys.stderr)
    print("  这份代码就是你正在起的那份 —— 修好的改动若没落地，现场会继续复现。",
          file=sys.stderr)
    print(f"  更新： git -C \"{here}\" pull --ff-only && hive cluster restart",
          file=sys.stderr)
    print("  跳过本提醒：HIVE_SKIP_VERSION_GATE=1", file=sys.stderr)


def cmd_cluster(args) -> int:
    """常驻集群入口：实现在 hive_cluster.py，缺模块时给出可操作的错误。"""
    # `hive daemon` 是 cluster 的别名（argparse alias 不保留用户输入的命令名）；
    # daemon 默认带 MCP HTTP，除非显式 --no-mcp。
    raw = sys.argv[1:]
    if "daemon" in raw and "--no-mcp" not in raw:
        args.mcp = True
    # 起集群之前先自检「我现在跑的这份是不是最新的」。
    # 2026-11-24：修好的四个坑因为没 commit / 没更新到实际运行的那份而白修，
    # 文档说已修、现场照样 MemoryError。提醒走 stderr，绝不改变退出码。
    if getattr(args, "action", "") in ("start", "restart"):
        _warn_if_tool_repo_behind()
    try:
        import hive_cluster
    except ImportError as exc:
        raise HiveError(
            "找不到 hive_cluster.py；集群是随仓库走的可选件，"
            "请确认它和 hive.py 在同一目录（或重新 clone 工具仓）") from exc
    try:
        rc = hive_cluster.run_cli(args)
    except hive_cluster.ClusterError as exc:
        raise HiveError(str(exc)) from exc
    # `cluster start/restart` 顺带把看板也拉起来：看板与集群是两个进程，
    # 但人的心智里「重启服务」= 一切恢复。此前 cluster 在 DASH_AUTOSTART_SKIP 里，
    # 于是「重启完还是打不开看板」，只能再想起来手动 `hive dash start`。
    # `cluster stop` 不动看板（只停集群，看板照旧可读），要停用 `hive dash stop`。
    if rc == 0 and getattr(args, "action", "") in ("start", "restart"):
        if os.environ.get("HIVE_DASH_AUTOSTART", "1").lower() not in ("0", "false", "no", "off"):
            # force=True：显式 start 不该被 autostart 的 5 分钟节流挡住——
            # 否则「刚跑过别的命令 → cluster start → 看板还是没起」，人只会更困惑。
            # 失败**要说话**：2026-11-24 的现场就是这里静默吞异常 —— 集群起来了、
            # 看板没起，人只看到下一行「看板 未运行」，还得从头猜为什么。
            ok, err = False, ""
            try:
                ok = dashboard_ensure(wait=3.0, force=True)
            except Exception as exc:   # noqa: BLE001 —— 看板起不来不该把集群启动判失败
                err = f"{type(exc).__name__}: {exc}"
            if not ok:
                print("看板自启失败（不影响集群）"
                      + (f"：{err}" if err else "：3 秒内未就绪")
                      + "；执行 hive dash start 可看到详细报错",
                      file=sys.stderr)
        print(dashboard_status_line())
    return rc


# --------------------------------------------------------------------------- #
# 看板服务的「按需自愈」
#
# 背景（2026-10-27 实测）：本项目常年跑在 `chroot /compat/ubuntu` 这类没有 init
# 的 Linux 兼容层里，systemd --user 是 offline、cron 守护进程根本不跑、
# `crontab @reboot` 写进去也是一张废纸（日志文件从未生成）。所以「开机自启」在
# 这种环境里没有落点。
#
# 换个思路：不追求「开机就在」，而是「用的时候就一定在」——每次跑 hive 命令
# 顺手探一下端口，不通就幂等拉起 dashboard-service.sh。三个平台同一套逻辑，
# 不依赖 init/cron/launchd。
#
# 想关掉：HIVE_DASH_AUTOSTART=0
# 想调探测频率（秒）：HIVE_DASH_AUTOSTART_TTL（默认 300，避免反复 spawn）
# 想换端口：HIVE_DASHBOARD_PORT（默认 8787，与 scripts/ 各脚本、serve.py 同一来源）
# 想换绑定地址：HIVE_DASHBOARD_HOST（默认 0.0.0.0；收回本机写 127.0.0.1）
# --------------------------------------------------------------------------- #
DASH_DEFAULT_PORT = _PORT_DASHBOARD
DASH_AUTOSTART_SKIP = {"dash", "dashboard", "init", "cluster", "ports",
                       "autoupdate"}


def dashboard_port() -> int:
    try:
        return int(os.environ.get("HIVE_DASHBOARD_PORT") or DASH_DEFAULT_PORT)
    except (TypeError, ValueError):
        return DASH_DEFAULT_PORT


def dashboard_host() -> str:
    """看板绑定地址（env > hive_ports 默认 0.0.0.0）。"""
    raw = (os.environ.get(_DASH_HOST_ENV) or "").strip()
    return raw or _HOST_DASHBOARD


def dashboard_url(port: int | None = None, host: str | None = None) -> str:
    """给人点的地址：绑 0.0.0.0 时换成可访问的本机/局域网 IP。"""
    port = port or dashboard_port()
    bind = (host or dashboard_host()) or ""
    if bind in ("", "0.0.0.0", "::", "*"):
        bind = _lan_ip() or "127.0.0.1"
    elif bind == "::1":
        bind = "[::1]"
    return f"http://{bind}:{port}/"


def _lan_ip() -> str:
    """猜本机局域网 IP（不发包：UDP connect 只让内核选路由）。失败回空串。"""
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.2)
        sock.connect(("192.0.2.1", 9))   # TEST-NET-1，不会被真发出
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


def dashboard_probe(port: int | None = None, timeout: float = 0.25) -> bool:
    """纯 TCP 探活：连得上就当在跑。不走 HTTP 是为了不去碰 /healthz 那种不存在的路由。"""
    import socket
    # 绑 0.0.0.0 时连 127.0.0.1 一样通；绑到某个具体网卡地址时只认那个地址，
    # 否则探活会永远"没起"，ensure 每轮都去重复拉起。
    host = dashboard_host()
    target = "127.0.0.1" if host in ("", "0.0.0.0", "::", "*") else host
    try:
        sock = socket.socket()
        sock.settimeout(timeout)
        try:
            return sock.connect_ex((target, port or dashboard_port())) == 0
        finally:
            sock.close()
    except OSError:
        return False


def dashboard_script() -> Path | None:
    """按平台挑服务脚本。

    以前固定先找 .sh：Windows 上会选中一个只有 Linux 能跑的文件，然后拿
    `/bin/sh` 去执行它 —— WinError 2，`hive dash start/stop` 在 Windows 上
    等于完全不可用（2026-10-30 实测）。顺序按平台来，另一个平台的文件不碰。
    """
    root = Path(__file__).resolve().parent / "scripts"
    names = (("dashboard-service.cmd", "dashboard-service.sh")
             if os.name == "nt" else
             ("dashboard-service.sh", "dashboard-service.cmd"))
    for name in names:
        cand = root / name
        if cand.exists():
            return cand
    return None


def _decode_console(raw: bytes) -> str:
    """把服务脚本的输出解成 str。

    脚本是 `cmd` / `sh` 跑的，中文按**控制台代码页**输出（简体中文机器是 cp936），
    而 hive 自己的 stdout 通常是 UTF-8。以前直接把子进程的字节转发给终端，于是
    `未运行（PID 文件残留）` 显示成 `未运行（PID 文件残留�?` —— 看着像编码坏了，
    实际只是没解码。顺序：UTF-8 严格 → OEM/GBK → replace，绝不为一个坏字符丢整行。
    """
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in ("oem", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _emit(stream, text: str) -> None:
    """把解码后的文本写回调用方的流；编码装不下就按 replace 写，绝不抛。"""
    if not text:
        return
    enc = getattr(stream, "encoding", None) or "utf-8"
    try:
        stream.write(text)
    except UnicodeEncodeError:
        stream.write(text.encode(enc, "replace").decode(enc, "replace"))
    stream.flush()


def _dashboard_run_script(action: str, port: int | None = None,
                          interval: int | None = None) -> int:
    """调用服务脚本（PID/日志/幂等都在脚本里，命令行走同一条路，避免两套实现打架）。"""
    script = dashboard_script()
    if script is None:
        print("找不到 scripts/dashboard-service.sh（或 .cmd）", file=sys.stderr)
        return 1
    env = dict(os.environ)
    env["PORT"] = str(port or dashboard_port())
    # 两个名字都传：脚本侧以 HIVE_DASHBOARD_PORT 为唯一来源，PORT 是历史兼容。
    env["HIVE_DASHBOARD_PORT"] = env["PORT"]
    env[_DASH_HOST_ENV] = dashboard_host()
    if interval:
        env["INTERVAL"] = str(interval)
    if script.suffix == ".cmd":
        cmd = ["cmd", "/c", str(script), action]
    else:
        cmd = ["/bin/sh", str(script), action]
    try:
        # 三件事必须一起做，缺一个就出事故（2026-11-01 实测）：
        #   * no_window_kwargs()：父进程没有控制台时，console 子进程会各自新建
        #     一个**可见**控制台（现场那两扇标题 `find "11916"` 的窗口就是这么来的）；
        #   * stdin=DEVNULL：给不到真正的 stdin 时，管道右半边会阻塞在读 stdin 上；
        #   * stdout/stderr 走**临时文件**而不是 PIPE —— 用 PIPE 的话，脚本里
        #     `Start-Process` 起的看板会继承管道句柄，`run()` 于是等到天荒地老
        #     （实测 120s 超时都等不到 EOF）。文件句柄没人等它关，读完就走。
        # 顺带：直接继承 stdout 也不行 —— 无控制台的 cmd 的 echo 会静默丢失。
        with tempfile.TemporaryFile() as fout, tempfile.TemporaryFile() as ferr:
            proc = subprocess.run(cmd, env=env, timeout=120,
                                  stdin=subprocess.DEVNULL, stdout=fout, stderr=ferr,
                                  **no_window_kwargs())
            fout.seek(0)
            ferr.seek(0)
            out_raw = fout.read()
            err_raw = ferr.read()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"执行 {script.name} {action} 失败：{exc}", file=sys.stderr)
        return 1
    _emit(sys.stdout, _decode_console(out_raw))
    _emit(sys.stderr, _decode_console(err_raw))
    return proc.returncode


def _dashboard_spawn(port: int | None = None, interval: int | None = None) -> bool:
    """脱离当前会话后台拉起，绝不阻塞调用方（dashboard 起来可能要 1~2 秒）。"""
    script = dashboard_script()
    if script is None:
        return False
    env = dict(os.environ)
    env["PORT"] = str(port or dashboard_port())
    env["HIVE_DASHBOARD_PORT"] = env["PORT"]
    env[_DASH_HOST_ENV] = dashboard_host()
    if interval:
        env["INTERVAL"] = str(interval)
    if script.suffix == ".cmd":
        cmd = ["cmd", "/c", str(script), "start"]
    else:
        cmd = ["/bin/sh", str(script), "start"]
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
              "stderr": subprocess.DEVNULL, "env": env, "cwd": str(Path(__file__).resolve().parent)}
    if os.name == "nt":
        # 这里曾经用 DETACHED_PROCESS「彻底脱离会话」，结果是**看板根本起不来**：
        # DETACHED 的 cmd 没有控制台，而 .cmd 里紧接着调 powershell 的 Start-Process
        # —— 无控制台的 powershell 会卡在控制台分配上（2026-11-01 实测：cmd 进程
        # 30 秒不退出、dashboard 永远不通、日志一个字都没有，PID 文件倒是写了个死 pid）。
        # 改 CREATE_NO_WINDOW：给一个**不可见但真实存在**的控制台，powershell 正常返回
        # （实测 1.0s 内就绪）；dashboard 由 Start-Process -WindowStyle Hidden 起，
        # 自带独立控制台，父进程退出后照旧活着。
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | \
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def dashboard_ensure(port: int | None = None, wait: float = 0.0,
                     force: bool = False) -> bool:
    """确保看板在跑。已在跑→秒返回；刚试过→按 TTL 节流；其余→后台拉起后可选等待就绪。"""
    port = port or dashboard_port()
    if dashboard_probe(port):
        return True
    stamp_dir = DEFAULT_STATE / "run"
    stamp = stamp_dir / "dash-ensure.stamp"
    try:
        ttl = float(os.environ.get("HIVE_DASH_AUTOSTART_TTL") or 300)
    except ValueError:
        ttl = 300.0
    if not force and ttl > 0:
        try:
            if time.time() - stamp.stat().st_mtime < ttl:
                return False   # 刚拉过还没起来，别在几秒内狂 spawn
        except OSError:
            pass
    try:
        stamp_dir.mkdir(parents=True, exist_ok=True)
        stamp.touch()
    except OSError:
        pass
    _dashboard_spawn(port)
    deadline = time.time() + max(0.0, wait)
    while time.time() < deadline:
        if dashboard_probe(port, timeout=0.1):
            return True
        time.sleep(0.2)
    return dashboard_probe(port)


def dashboard_status_line() -> str:
    """给人看的一行：**看板地址 + 在不在跑**。

    为什么单独抽出来：端口规划里 8787 是看板、8788 是集群 HTTP，两个都长成
    `http://<ip>:87xx`。此前 `hive status` / `cluster status` 只报集群地址
    （8788），人照着敲成 `http://192.168.0.100:8787` 还是 `:8788` 全靠记——
    敲错了浏览器只会转圈，看起来就像「看板挂了」。所以这里把**当前真实可用的
    看板 URL**直接打出来，端口/绑定地址都以 `dashboard_url()` 为准（唯一来源
    `hive_ports.py`），不需要任何人再背一遍。
    """
    port = dashboard_port()
    url = dashboard_url(port)
    if dashboard_probe(port):
        return f"看板 {url}  运行中"
    host = dashboard_host()
    if host in ("127.0.0.1", "::1"):
        return f"看板 {url}  未运行（只绑本机；远程用 ssh -L {port}:127.0.0.1:{port}）"
    return f"看板 {url}  未运行（hive dash start 拉起）"


def _dashboard_autostart(args) -> None:
    """挂在 main() 入口：任何子命令都顺手把看板兜住，失败绝不影响主流程。"""
    if os.environ.get("HIVE_DASH_AUTOSTART", "1").lower() in ("0", "false", "no", "off"):
        return
    # 测试期间不要偷偷拉起后台服务：既污染环境，也可能占住 8787 端口。
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("HIVE_TESTING"):
        return
    name = getattr(getattr(args, "func", None), "__name__", "")
    name = name[4:] if name.startswith("cmd_") else ""
    if name in DASH_AUTOSTART_SKIP:
        return
    try:
        dashboard_ensure()
    except Exception:      # noqa: BLE001 —— 兜底自愈绝不能把正常命令带崩
        pass


def cmd_dash(args) -> int:
    action = getattr(args, "action", "ensure") or "ensure"
    port = args.port or dashboard_port()
    # 显式 --host 覆盖环境变量（写进本进程的 env，脚本/子进程一路继承下去）
    if getattr(args, "host", None):
        os.environ[_DASH_HOST_ENV] = str(args.host)
    url = dashboard_url(port)
    if action == "url":
        print(url)
        return 0
    if action == "status":
        return _dashboard_run_script("status", port)
    if action == "stop":
        return _dashboard_run_script("stop", port)
    if action == "restart":
        _dashboard_run_script("stop", port)
        rc = _dashboard_run_script("start", port, args.interval)
        if rc == 0:
            print(f"看板地址：{url}")
        return rc
    # ensure / start
    if dashboard_probe(port):
        print(f"看板已在运行：{url}")
        return 0
    if action == "ensure":
        ok = dashboard_ensure(port, wait=max(1.0, float(args.wait)), force=True)
        if ok:
            print(f"看板已就绪：{url}（绑定 {dashboard_host()}）")
            return 0
        print(f"看板未能起来，看日志：{DEFAULT_STATE / 'logs' / 'dashboard.err.log'}", file=sys.stderr)
        return 1
    rc = _dashboard_run_script("start", port, args.interval)
    # 脚本自己只报 pid/端口，不报「该在浏览器里敲什么」——这里补上确切地址，
    # 免得又把 8787 记成 8788。
    if rc == 0:
        print(f"看板地址：{url}（绑定 {dashboard_host()}）")
    return rc


# --------------------------------------------------------------- 技能注册表（T-0821）
#
# 技能包（skills/<id>/skill.json）的**唯一来源是 hiveteam 仓**，hive 只读不复制，
# 避免两份 manifest 慢慢漂移。这里只做三件事：读、按能力匹配、把「用了哪个技能
# 哪个版本」记进结果。执行技能不在这里（归 hiveteam 的 runtime/skill_runner.py）。

SKILL_REPO = "hiveteam"
SKILL_MANIFEST = "skill.json"


def skills_dir_of(hive) -> Path | None:
    """定位 hiveteam 仓的 skills/。解析不出唯一路径时返回 None，不猜。"""
    try:
        info = (hive.resolve_repos() or {}).get(SKILL_REPO) or {}
    except Exception:                      # 解析器缺失/仓库没登记
        return None
    path = info.get("path")
    if not path:
        return None
    root = Path(str(path)) / "skills"
    return root if root.is_dir() else None


def skill_hash(manifest: Path) -> str:
    """技能指纹：manifest 字节的 sha256 前 12 位。改一个字节就换指纹。"""
    import hashlib
    return hashlib.sha256(manifest.read_bytes()).hexdigest()[:12]


def load_skills(root: Path | None) -> list[dict]:
    """读全部技能；坏 manifest 单独记 error，不拖垮整张列表。"""
    out: list[dict] = []
    if not root:
        return out
    for d in sorted(root.iterdir()):
        mf = d / SKILL_MANIFEST
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            out.append({"id": d.name, "error": f"manifest 解析失败：{exc}",
                        "capabilities": [], "_dir": str(d)})
            continue
        if not isinstance(data, dict):
            out.append({"id": d.name, "error": "manifest 不是对象", "capabilities": [],
                        "_dir": str(d)})
            continue
        data["_dir"] = str(d)
        data["_manifest"] = str(mf)
        try:
            data["_hash"] = skill_hash(mf)
        except OSError as exc:
            data["_hash"] = ""
            data["error"] = f"读不到 manifest：{exc}"
        out.append(data)
    return out


def skill_record(skill: dict) -> dict:
    return {"id": skill.get("id") or "", "version": str(skill.get("version") or ""),
            "hash": skill.get("_hash") or ""}


def skill_match(needs, skills) -> tuple[dict, list]:
    """卡面 needs → 技能能力。精确匹配，不做「名字相近」的猜测。

    返回 (matched, unmatched)：matched 是 {need: skill}，unmatched 是没被任何技能
    声明的 need。unmatched 不等于「不可派」——普通能力词（code/python）由 agent
    的 abilities 覆盖，这里的判定只回答「有没有技能能承担它」。
    """
    matched: dict = {}
    unmatched: list = []
    for need in [str(n).strip() for n in (needs or []) if str(n).strip()]:
        hit = [s for s in (skills or [])
               if need in (s.get("capabilities") or []) and not s.get("error")]
        if hit:
            matched[need] = hit[0]
        else:
            unmatched.append(need)
    return matched, unmatched


def skills_for_card(hive, card: dict) -> list[dict]:
    matched, _ = skill_match(card.get("needs") or [], load_skills(skills_dir_of(hive)))
    return [skill_record(s) for s in matched.values()]


def skill_hint_for(hive, needs) -> str:
    """派单失败时的技能线索：这个能力其实有技能能承担，只是没有机器登记。

    只回答「有没有技能」，不承诺「派人就能跑」；没有技能认领时返回空串，
    照旧由原有「能力缺失 / 仓不匹配」那几条原因说话。
    """
    try:
        skills = load_skills(skills_dir_of(hive))
    except Exception:
        return ""
    matched, _ = skill_match(needs or [], skills)
    if not matched:
        return ""
    parts = [f"{need} -> {s.get('id')}@{s.get('version')}(hash={s.get('_hash')})"
             for need, s in matched.items()]
    return ("技能线索：" + "；".join(parts)
            + "。技能已注册但本机没有 agent 声明对应能力，"
              "派单前先让该 agent 的 abilities 覆盖它")


def _skills_or_fail(hive) -> tuple[Path, list]:
    root = skills_dir_of(hive)
    if root is None:
        raise HiveError(
            f"找不到 {SKILL_REPO} 仓的 skills/：先 `hive repo list` 确认该仓路径，"
            f"或用 `hive repo bind {SKILL_REPO} <路径>` 绑定")
    return root, load_skills(root)


def cmd_skill(args) -> None:
    action = args.action
    h = Hive(args.dir)
    root, skills = _skills_or_fail(h)
    if action == "list":
        if not skills:
            print(f"{root} 下没有技能")
            return
        for s in skills:
            if s.get("error"):
                print(f"  ! {s['id']}: {s['error']}")
                continue
            caps = ",".join(s.get("capabilities") or [])
            print(f"  {s['id']}@{s.get('version')}  [{caps}]  hash={s.get('_hash')}")
        return

    if action == "show":
        hit = [s for s in skills if s.get("id") == args.name]
        if not hit:
            raise HiveError(f"没有这个技能：{args.name}")
        s = hit[0]
        if s.get("error"):
            raise HiveError(f"{args.name}: {s['error']}")
        print(f"id:          {s.get('id')}")
        print(f"version:     {s.get('version')}")
        print(f"hash:        {s.get('_hash')}")
        print(f"capabilities:{','.join(s.get('capabilities') or [])}")
        print(f"owner:       {s.get('owner')}")
        print(f"tools:       {','.join(s.get('required_tools') or [])}")
        print(f"dir:         {s.get('_dir')}")
        return

    if action == "search":
        q = (args.query or "").strip().lower()
        rows = []
        for s in skills:
            if s.get("error"):
                continue
            if args.capability and args.capability not in (s.get("capabilities") or []):
                continue
            if args.owner and args.owner != s.get("owner"):
                continue
            if q and q not in json.dumps(s, ensure_ascii=False).lower():
                continue
            rows.append(s)
        if not rows:
            print("没有匹配的技能（按能力/owner/关键词过滤后为空）")
            return
        for s in rows:
            print(f"  {s['id']}@{s.get('version')}  hash={s.get('_hash')}")
        return

    if action == "verify":
        script = Path(str((h.resolve_repos() or {}).get(SKILL_REPO, {}).get("path") or "")) / "scripts" / "validate_skills.py"
        if not script.is_file():
            raise HiveError(f"找不到 {script}；技能校验器在 hiveteam 仓，先确认仓路径")
        rc = subprocess.run([sys.executable, str(script)],
                            cwd=str(script.parent.parent)).returncode
        print("技能注册表校验通过" if rc == 0 else "技能注册表校验失败")
        raise SystemExit(rc)

    if action == "match":
        needs = [x.strip() for x in (args.needs or "").split(",") if x.strip()]
        matched, unmatched = skill_match(needs, skills)
        for need in needs:
            if need in matched:
                s = matched[need]
                print(f"  {need} -> {s['id']}@{s.get('version')} (hash={s.get('_hash')})")
            else:
                print(f"  {need} -> 无技能声明该能力（按 agent abilities 走普通派单）")
        if args.strict and unmatched:
            raise SystemExit(2)
        return

    raise HiveError(f"未知 skill 动作：{action}")


def cmd_whoami(args) -> None:
    h = Hive(args.dir)
    host = current_host()
    print(f"host:  {host}")
    agents = []
    try:
        agents = list(h.agents().keys())
    except Exception:
        agents = []
    # 只报本机的 agent：协调仓里躺着全集群的登记，别人的 abilities 与本机无关。
    local = [n for n in agents if agent_host(agent_cfg_or_empty(h, n)) == host]
    if not local:
        print(f"本机（{host}）没有登记 agent，先 `hive agent add`")
    for name in local:
        cfg = agent_cfg_or_empty(h, name)
        abilities = sorted(set((cfg.get("abilities") or []) + (cfg.get("capabilities") or [])))
        repos = sorted((cfg.get("repos") or {}).keys())
        print(f"agent: {name}")
        print(f"  abilities: {', '.join(abilities) or '-'}")
        print(f"  repos:     {', '.join(repos) or '-'}")
        if args.skills:
            root = skills_dir_of(h)
            skills = load_skills(root)
            covered = [s for s in skills if not s.get("error")
                       and set(s.get("capabilities") or []) & set(abilities)]
            if not covered:
                print("  skills:    本机 abilities 没有覆盖任何已注册技能")
            else:
                for s in covered:
                    print(f"  skills:    {s['id']}@{s.get('version')} (hash={s.get('_hash')})")

def _load_external_relay():
    """按路径加载同仓 scripts/external_relay.py（scripts 目录不是 Python 包）。"""
    import importlib.util
    relay_path = Path(__file__).resolve().parent / "scripts" / "external_relay.py"
    spec = importlib.util.spec_from_file_location("hive_external_relay", relay_path)
    if spec is None or spec.loader is None:
        raise HiveError(f"无法加载外网中继模块: {relay_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cmd_external(args) -> int:
    """hive external pull|list|show：外网提交中继（不自动合入、不打印 token）。"""
    relay = _load_external_relay()
    action = getattr(args, "external_action", "")
    hive_dir = Path(getattr(args, "dir", ".") or ".")
    as_json = bool(getattr(args, "json", False))
    try:
        if action == "pull":
            from_dir = str(getattr(args, "from_dir", "") or "").strip()
            url = str(getattr(args, "url", "") or "").strip()
            want = str(getattr(args, "submission", "") or "").strip()
            if bool(from_dir) == bool(url):
                print("错误: pull 需要且只能指定 --from-dir 或 --url 之一", file=sys.stderr)
                return 2
            if url:
                results = relay.pull_from_url(
                    hive_dir, url, str(getattr(args, "token_file", "") or ""), want)
            else:
                results = relay.pull_from_dir(hive_dir, from_dir, want)
            slim = [{"status": r.get("status"), "submission_id": r.get("submission_id"),
                     "path": r.get("path")} for r in results]
            if as_json:
                print(json.dumps({"ok": True, "count": len(slim), "results": slim},
                                 ensure_ascii=False, indent=2))
            elif not slim:
                print("没有待导入的 pending 提交")
            else:
                for r in slim:
                    print(f"{r['status']}: {r['submission_id']} -> {r['path']}")
            return 0
        if action == "list":
            rows = relay.list_imported(hive_dir)
            if as_json:
                print(json.dumps({"schema": "hive.external.submissions/v1",
                                  "count": len(rows), "submissions": rows},
                                 ensure_ascii=False, indent=2))
            elif not rows:
                print("(no external submissions)")
            else:
                print("submission_id\tcard_id\tagent_id\tbase\tsize\timported_at")
                for r in rows:
                    print("\t".join([
                        str(r.get("submission_id") or ""),
                        str(r.get("card_id") or ""),
                        str(r.get("agent_id") or ""),
                        str(r.get("base") or ""),
                        str(r.get("size") or 0),
                        str(r.get("imported_at") or ""),
                    ]))
            return 0
        if action == "show":
            sid = str(getattr(args, "submission_id", "") or "").strip()
            meta = relay.load_imported(hive_dir, sid)
            if not meta:
                print(f"错误: 未找到已导入提交: {sid}", file=sys.stderr)
                return 1
            print(json.dumps(meta, ensure_ascii=False, indent=2))
            return 0
        if action == "trial":
            sid = str(getattr(args, "submission_id", "") or "").strip()
            meta = relay.load_imported(hive_dir, sid)
            if not meta:
                print(f"错误: 未找到已导入提交: {sid}", file=sys.stderr)
                return 1
            card_id = (str(getattr(args, "card", "") or "").strip()
                       or str(meta.get("card_id") or "").strip())
            card = None
            for cp in iter_card_paths(hive_dir, card_id):
                try:
                    data, _body = parse_card(cp)
                except HiveError:
                    continue
                data.setdefault("id", card_id)
                data["_path"] = cp
                card = data
                break
            if card is None:
                print(f"错误: 任务卡不存在: {card_id}", file=sys.stderr)
                return 1
            repo_arg = str(getattr(args, "repo", "") or "").strip()
            if repo_arg:
                repo_path = Path(repo_arg).expanduser().resolve()
                if not (repo_path / ".git").exists():
                    print(f"错误: 代码仓不是 git 仓库: {repo_path}", file=sys.stderr)
                    return 1
            else:
                repo_name = str(card.get("repo") or "hive").strip()
                env_path = hive_repos.env_override(repo_name) if hive_repos is not None else ""
                if env_path and Path(env_path).expanduser().is_dir():
                    repo_path = Path(env_path).expanduser().resolve()
                else:
                    try:
                        hv = Hive(hive_dir)
                        repo_path = local_repo_path(hv, repo_name, None)
                    except HiveError as exc:
                        print(f"错误: 无法解析代码仓 {repo_name}: {exc}", file=sys.stderr)
                        return 1
            def _trial_runner(cmd, cwd, timeout):
                try:
                    proc = run_verify(cmd, cwd=cwd, timeout=timeout)
                    text = ((proc.stdout or "") + (proc.stderr or "")).replace("\r\n", "\n")
                    return proc.returncode, "\n".join(text.splitlines()[-30:])
                except Exception as exc:  # noqa: BLE001
                    if "TimeoutExpired" in type(exc).__name__:
                        return 124, f"timeout after {timeout}s"
                    return 1, str(exc)[:500]
            result = relay.trial_submission(
                hive_dir, sid, repo_path=repo_path, card=card,
                verify_runner=_trial_runner,
                keep=bool(getattr(args, "keep", False)),
                verify_timeout=int(getattr(args, "timeout", 600) or 600),
            )
            if as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print("external trial %s: %s card=%s base=%s" % (
                    "PASS" if result.get("ok") else "FAIL", sid,
                    result.get("card"), result.get("base")))
                print("changed_files: " + ", ".join(result.get("changed_files") or []))
                for v in result.get("verify") or []:
                    print("- [%s] %s" % (v.get("code"), v.get("cmd")))
                    if v.get("code") != 0 and v.get("tail"):
                        print(v.get("tail"))
                if result.get("worktree"):
                    print("worktree: " + str(result["worktree"]))
            return 0 if result.get("ok") else 1
        print("错误: 未知 external 子命令", file=sys.stderr)
        return 2
    except relay.RelayError as exc:
        print("错误: " + str(exc), file=sys.stderr)
        return 1


def _resolve_remotes_repo(args):
    """解析 remotes 目标仓：--dir 直指任意仓；--repo 按名称映射到本机路径。"""
    repo_dir = str(getattr(args, "repo_dir", "") or "").strip()
    if repo_dir:
        path = Path(repo_dir).expanduser().resolve()
        return path, path.name
    name = str(getattr(args, "repo_name", "") or "").strip() or "hive"
    candidates = []
    if hive_repos is not None:
        env_path = hive_repos.env_override(name)
        if env_path:
            candidates.append(Path(env_path).expanduser())
        try:
            entry = hive_repos.BindingStore(host=current_host()).get(name)
            if entry and entry.get("path"):
                candidates.append(Path(str(entry["path"])).expanduser())
        except Exception:  # noqa: BLE001
            pass
    coord = Path(getattr(args, "dir", ".") or ".").expanduser().resolve()
    if coord.name == name:
        candidates.append(coord)
    candidates.append(coord.parent / name)
    for cand in candidates:
        if (cand / ".git").exists():
            return cand.resolve(), name
    try:
        h = Hive(coord)
        return local_repo_path(h, name, None).expanduser().resolve(), name
    except Exception as exc:  # noqa: BLE001
        raise HiveError(
            f"找不到代码仓 {name!r}（可用 --dir PATH 直接指定，"
            f"或设置 HIVE_REPO_{re.sub(r'[^A-Za-z0-9]', '_', name).upper()}）：{exc}")


def cmd_remotes(args) -> int:
    """hive remotes status/sync：多远端 main 对齐（默认 dry-run）。"""
    if hive_remotes is None:
        raise HiveError("hive_remotes.py 不可用（部署缺少该模块）")
    action = str(getattr(args, "remotes_action", "") or "status")
    path, name = _resolve_remotes_repo(args)
    if not (path / ".git").exists():
        raise HiveError(f"不是 git 仓库：{path}")
    try:
        if action == "sync":
            res = hive_remotes.sync(path, repo_name=name,
                                    apply=bool(getattr(args, "apply", False)))
        else:
            res = hive_remotes.status(path, repo_name=name)
    except hive_remotes.RemotesError as exc:
        raise HiveError(str(exc))
    if bool(getattr(args, "json", False)):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(hive_remotes.summary_text(res))
    return 0 if res.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hive", description="多机 AI Agent 协同任务总线")
    p.add_argument("--dir", default=os.environ.get("HIVE_DIR", "."),
                   help="协调仓库路径（默认 $HIVE_DIR 或当前目录）")
    p.add_argument("--all-projects", action="store_true",
                   help="fetch 一次全量 ref（等价 HIVE_FETCH_ALL=1，供总控/看板/doctor/archive）")
    p.add_argument("-V", "--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("clone-fresh", help="一条命令干净克隆：git clone + init --fresh")
    s.add_argument("dest", help="目标目录（必须不存在或为空）")
    s.add_argument("--remote", default=DEFAULT_CLONE_REMOTE,
                   help=f"git 远端 URL（默认 {DEFAULT_CLONE_REMOTE}）")
    s.add_argument("--branch", default="main",
                   help="分支：seed（干净 seed 分支）或 main（默认；clone 后 fresh 清理）")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="只打印将执行的步骤，不写任何文件")
    s.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    s.set_defaults(func=cmd_clone_fresh)

    s = sub.add_parser("init", help="初始化协调仓库")
    s.add_argument("--remote", help="git 远端 URL")
    s.add_argument("--fresh", action="store_true",
                   help="清理维护者运行数据（tasks/results/inbox 等），生成干净新用户系统")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="配合 --fresh：只列出将删除/保留的文件，不写任何文件")
    s.add_argument("--force", action="store_true",
                   help="配合 --fresh：确认清理非空工作区（不加只打印用法，不删任何东西）")
    s.add_argument("--cluster", action="store_true",
                   help="顺便拉起本机集群（秒级同步进度/租约；也可事后 hive cluster start）")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("agent", help="登记 / 查看 agent")
    s.add_argument("action", choices=["add", "list", "show", "enroll", "revoke"])
    s.add_argument("--name")
    s.add_argument("--role", choices=["worker", "controller"],
                   help="MCP token 的角色（enroll 时用；默认 worker）")
    s.add_argument("--command", help="执行命令（prompt 从 stdin 传入）")
    s.add_argument("--manual", action="store_true", help="GUI 半自动模式（等价 --mode manual）")
    s.add_argument("--mode", choices=list(AGENT_MODES),
                   help="exec=调用 agent；verify=只跑验收；manual=等人；"
                        "accept=派单—接单（定时任务唤起 AI 自己来接）")
    s.add_argument("--accept-window-minutes", type=int, default=None,
                   help="accept 模式的接单窗口（分钟，缺省 180）；"
                        "必须大于定时任务唤醒周期")
    s.add_argument("--abilities", nargs="*",
                   help="能力注册表，如 code ci docs verify")
    s.add_argument("--capabilities", nargs="*")
    s.add_argument("--projects", nargs="+", metavar="SLUG",
                   help="该 agent 加入的项目（逗号分隔或多值，缺省/老配置=default）；"
                        f"规则 {PROJECT_RULE}")
    s.add_argument("--all-projects", action="store_true", default=argparse.SUPPRESS,
                   help="show/add 时用全量 fetch（等价 HIVE_FETCH_ALL=1）")
    s.add_argument("--repo", action="append", metavar="NAME=PATH")
    s.add_argument("--worktrees", help="worktree 根目录")
    s.add_argument("--launch", help="manual 模式下打开 GUI 的命令，支持 {worktree}/{task}/{prompt}")
    s.add_argument("--dispatchable", action="store_true",
                   help="manual agent 也接受自动分派（那台机器上有常驻 worker 会接活）；"
                        "不加则 dispatch 一律跳过它")
    s.add_argument("--max-concurrency", type=int, default=1)
    s.add_argument("--host",
                   help="agent 所在机器名（多机协作用来路由；默认取当前 hostname）")
    s.add_argument("--json", action="store_true",
                   help="show 才用：输出配置 + machine_digest + 本机不可领的卡（结构化）")
    s.set_defaults(func=cmd_agent)

    s = sub.add_parser("repo", help="本机代码仓路径：查看/扫描/记忆/主控代记")
    s.add_argument("action", choices=["list", "scan", "bind", "unbind", "remember"])
    s.add_argument("name", nargs="?", help="仓名（bind/unbind/list/scan 过滤用）")
    s.add_argument("path", nargs="?", help="本机绝对路径（bind 用）")
    s.add_argument("--json", action="store_true", help="list/scan 输出 JSON")
    s.add_argument("--host", help="remember 用：替哪台机器记（机器名）")
    s.add_argument("--repo", action="append", metavar="NAME=PATH",
                   help="remember 用：可重复，如 --repo hive=/home/x/hive")
    s.set_defaults(func=cmd_repo)

    s = sub.add_parser("draft", help="任务卡草稿：agent 出题、人确认后转正")
    s.add_argument("action", choices=["new", "list", "lint", "adopt"])
    s.add_argument("file", nargs="?", help="草稿文件名（drafts/<file>）")
    s.add_argument("--repo", default="hive", help="草稿针对哪个代码仓（默认 hive）")
    s.add_argument("--id", help="转正时指定任务号（默认取当前最大号 +1）")
    s.set_defaults(func=cmd_draft)

    s = sub.add_parser("task", help="任务卡")
    s.add_argument("action", choices=["new", "list", "retime", "move"])
    s.add_argument("--json", action="store_true",
                   help="list 才用：输出 JSON（含 card_state / result / owner）")
    s.add_argument("--agent", default=None,
                   help="list 才用：按这台机器算 machine_ok / machine_reasons"
                        "（默认取 $HIVE_AGENT；都没有时该字段为 null）")
    s.add_argument("--state", nargs="*", metavar="STATE",
                   help="list 才用：只列这些显示态，如 submitted failed（可多值）")
    s.add_argument("--project", action="append", metavar="SLUG",
                   help="项目命名空间（缺省 default）：new/move 单个，list 可多值；"
                        f"规则 {PROJECT_RULE}")
    s.add_argument("--series", metavar="NAME",
                   help="new 用：把卡挂进一个系列（只读逻辑组，不参与调度）；"
                        "规则与项目名相同（[a-z0-9][a-z0-9-]{0,31}）")
    s.add_argument("--series-role", dest="series_role", choices=SERIES_ROLE_CHOICES,
                   help="new 用：系列内角色 main/verify/docs/followup（缺省 main）；"
                        "verify 卡全部 done 才算系列完成")
    s.add_argument("--discovery-ref", dest="discovery_ref", metavar="discovery/<名>.md",
                   help="new 用：FDE Discovery 文档引用（只允许相对路径 "
                        "discovery/<名>.md，可带 #锚点）；只给 ref 默认 discovery_status=pending")
    s.add_argument("--discovery-status", dest="discovery_status",
                   metavar="{unreferenced,pending,signed,expired}",
                   help="new 用：Discovery 签字状态枚举（缺省：给了 ref 则 pending）；"
                        "signed 必须同时提供 --discovery-ref")
    s.add_argument("--business-outcome", dest="business_outcome",
                   help="new 用：业务方可感知的结果描述（FDE 卡）")
    s.add_argument("--demo-ref", dest="demo_ref",
                   help="new 用：可演示结果链接或路径（业务视图「已验证可用」必须非空）")
    s.add_argument("--from-discovery", dest="from_discovery", metavar="GROUP",
                   help="new 用：从已存在 Discovery 文档推导 series/discovery_ref/"
                        "discovery_status（FDE 建卡联动，T-1390）")
    s.add_argument("--apply", action="store_true",
                   help="retime 才用：真正写回卡面（默认只预演）")
    s.add_argument("--id")
    s.add_argument("--title")
    s.add_argument("--repo", required=False)
    s.add_argument("--base", default="main")
    s.add_argument("--priority", default="P1")
    s.add_argument("--needs", nargs="*", help="能力标签，如 windows exe")
    s.add_argument("--allow-unknown-needs", dest="allow_unknown_needs",
                   action="store_true",
                   help="new 用：放行当前没有 agent 声明的 needs 词；"
                        "卡面会写 unknown_needs，便于体检/看板识别（T-0803）")
    s.add_argument("--paths", nargs="*")
    s.add_argument("--paths-from-commit", dest="paths_from_commit", metavar="SHA",
                   help="new 用：从一次提交反推改动文件，并入 --paths"
                        "（减少手算漏项，T-0797）")
    s.add_argument("--paths-from-diff", dest="paths_from_diff", action="store_true",
                   help="new 用：从当前工作区（含未跟踪）反推改动文件，并入 --paths"
                        "（T-0797）")
    s.add_argument("--verify", action="append")
    s.add_argument("--verify-prose", dest="verify_prose", action="store_true",
                   help="new 用：显式放行「人工口径判据」（不过静态体检），"
                        "卡面会写 verify_prose: true（T-0801）")
    s.add_argument("--verify-requires", dest="verify_requires", nargs="*",
                   help="判据运行环境，如 torch avx2 posix；机器显式声明缺该能力时不派单")
    s.add_argument("--machine", action="append", metavar="REQ",
                   help="机器硬条件（T-0600），可重复传参或写成逗号串："
                        "os=linux / gpu>=24 / storage=local_only / "
                        "artifacts_on=<agent>；写进卡面 machine_requirements")
    s.add_argument("--local-artifacts", dest="local_artifacts", metavar="AGENT",
                   help="本机产物卡（T-0602）：一次写入 storage=local_only、"
                        "artifacts_on=AGENT 与 manual: true（--no-manual 可关）")
    s.add_argument("--no-manual", dest="no_manual", action="store_true",
                   help="配合 --local-artifacts：不写 manual: true"
                        "（卡仍参与普通派单，但 artifacts_on 仍只允许该机器领）")
    s.add_argument("--depends", nargs="*")
    s.add_argument("--lease", type=int, default=None,
                   help="租约分钟；不传按任务复杂度自动估算")
    s.add_argument("--timeout", type=int, default=None,
                   help="执行超时分钟；不传按任务复杂度自动估算")
    s.add_argument("--complexity", choices=sorted(COMPLEXITY_LEVELS),
                   help="显式声明复杂度档位（覆盖自动评分）")
    s.add_argument("--max-retries", dest="max_retries", type=int,
                   default=DEFAULT_MAX_RETRIES,
                   help="看门狗最多自动回收几次；用尽转 blocked 不再无限重派"
                        f"（默认 {DEFAULT_MAX_RETRIES}，0=一次都不自动重派）")
    s.add_argument("--body")
    s.add_argument("--body-file")
    s.set_defaults(func=cmd_task)

    s = sub.add_parser("series", help="系列任务：聚合查看 / 批量打标（只读组，不是调度单元）")
    s.add_argument("action", choices=["list", "show", "tag"])
    s.add_argument("name", nargs="?", help="show/tag 用：系列名")
    s.add_argument("tids", nargs="*", help="tag 用：任务号，如 T-0600 T-0601")
    s.add_argument("--project", help="list 用：只看这个项目组里的成员")
    s.add_argument("--json", action="store_true", help="输出 JSON（成员明细）")
    s.add_argument("--brief", action="store_true",
                   help="show 用：一屏简报（可直接贴进计划 / 留言）")
    s.add_argument("--series-role", dest="series_role", choices=SERIES_ROLE_CHOICES,
                   help="tag 用：把这些卡设成该角色（缺省保持原角色 / main）")
    s.set_defaults(func=cmd_series)

    s = sub.add_parser("plan", help="轻量计划：show / append-change（FDE v0.2）")
    s.add_argument("action", choices=["show", "append-change"], nargs="?", default="show",
                   help="show 查看计划各节摘要（缺省）/ append-change 追加变更记录一行")
    s.add_argument("group", nargs="?", help="计划组名（plans/<组>-plan.md）")
    s.add_argument("--json", action="store_true", help="show 用：输出 JSON")
    s.add_argument("--change", help="append-change 用：变化")
    s.add_argument("--reason", help="append-change 用：原因")
    s.add_argument("--impact", help="append-change 用：影响")
    s.add_argument("--date", help="append-change 用：日期 YYYY-MM-DD（缺省当天）")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="append-change 用：只打印改后内容，不写盘")
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("discovery", help="Discovery 文档生命周期：list / show / new / sign / expire / renew / diff / history / verify / attest / renewal-due（FDE v0.2/v0.4/v0.6）")
    s.add_argument("action", choices=["list", "show", "new", "sign", "expire", "renew", "diff", "history", "verify", "attest", "renewal-due"], nargs="?", default="list",
                   help="list 列表（缺省）/ show <组> 单组详情 / new <组> --scenario 建档 / "
                        "sign <组> --by --role 签字 / renew <组> --by --role 续签 / "
                        "diff <组> 字段级变更对比 / expire <组> --reason 过期 / "
                        "history <组> 签字事件史 / verify <组> 一键验链 / "
                        "attest add|sign|verify|revoke|show <组> 外部签署凭证 / "
                        "renewal-due --days N 续签提醒聚合")
    s.add_argument("group", nargs="?", help="show/new/sign/expire/renew/diff/history/verify/attest 用：Discovery 组名（同 series slug）")
    s.add_argument("target", nargs="?", help="attest add/sign/verify/show 用：attest 子动作后的 Discovery 组名")
    s.add_argument("--json", action="store_true", help="list/show/diff/attest verify 用：输出 JSON")
    s.add_argument("--scenario", help="new 用：业务场景名（替换模板标题占位）")
    s.add_argument("--by", help="sign/renew/expire/attest revoke 用：签字人姓名或操作人")
    s.add_argument("--role", help="sign/renew/attest sign 用：签字人角色")
    s.add_argument("--note", help="sign/renew/attest sign 用：可选说明")
    s.add_argument("--cosigner", action="append", default=None,
                   metavar="姓名:角色",
                   help="sign/renew 用：会签人（可多次，如 --cosigner 李四:交付负责人）")
    s.add_argument("--reason", help="expire / attest revoke 用：过期或吊销原因")
    s.add_argument("--provider", help="attest add 用：凭证提供方标签（如 local-hmac）")
    s.add_argument("--signer", help="attest add/sign 用：外部签署人姓名")
    s.add_argument("--file", help="attest add 用：凭证文件（相对协调仓路径）")
    s.add_argument("--at", help="attest add/sign 用：签署时间 ISO8601（缺省当前时间）")
    s.add_argument("--key-file", dest="key_file",
                   help="attest sign/verify 用：HMAC key 文件（协调仓内相对路径）")
    s.add_argument("--days", type=int, default=30,
                   help="renewal-due 用：签字龄期阈值天数（缺省 30，超过该天数记 due）")
    s.add_argument("--all", action="store_true", dest="all_groups",
                   help="attest verify 用：批量校验所有含 discovery/*.attest.json 的组")
    s.set_defaults(func=cmd_discovery)

    s = sub.add_parser("contract", help="签约台账（fde.contract/v1）：list / show / new / status / renew / end / expiring / milestone")
    s.add_argument("action", choices=["list", "show", "new", "status", "renew", "end", "expiring", "milestone"], nargs="?", default="list")
    s.add_argument("group", nargs="?", help="show/new/status/renew/end 用：Discovery 组名")
    s.add_argument("value", nargs="?", help="status 用：新状态 draft|active|ended")
    s.add_argument("--json", action="store_true", help="list/show/expiring 用：输出 JSON")
    s.add_argument("--customer", help="new 用：客户名")
    s.add_argument("--contract-no", dest="contract_no", help="new 用：合同号")
    s.add_argument("--scope", help="new 用：范围摘要")
    s.add_argument("--start", help="new 用：开始日期 YYYY-MM-DD")
    s.add_argument("--end", help="new/renew 用：结束日期 / 新的结束日期 YYYY-MM-DD")
    s.add_argument("--deliverables", nargs="*", default=None, help="new 用：交付物列表")
    s.add_argument("--status", dest="status_opt", default="draft",
                   help="new 用：初始状态（缺省 draft；status 子动作请用位置参数）")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="renew 用：只打印续签结果，不写盘")
    s.add_argument("--within", type=int, default=30,
                   help="expiring 用：未来 N 天内到期（缺省 30，含已过期）")
    s.add_argument("--name", help="contract milestone add/done 用：里程碑名称")
    s.add_argument("--due", help="contract milestone add 用：截止日期 YYYY-MM-DD")
    s.set_defaults(func=cmd_contract)

    s = sub.add_parser("tenant", help="多租户模型（fde.tenant/v1）：list / show / new / check / audit / assign / remove")
    s.add_argument("action", choices=["list", "show", "new", "check", "audit", "assign", "remove"], nargs="?", default="list")
    s.add_argument("tenant", nargs="?", help="show/new/assign/remove 用：租户 slug")
    s.add_argument("series_pos", nargs="*", default=None,
                   help="assign/remove 用：series 列表（空格分隔，也可用 --series）")
    s.add_argument("--json", action="store_true", help="list/show/check 用：输出 JSON")
    s.add_argument("--name", help="new 用：显示名")
    s.add_argument("--series", nargs="+", default=None,
                   help="new/assign/remove 用：series 列表（空格分隔）")
    s.set_defaults(func=cmd_tenant)

    s = sub.add_parser("fde", help="FDE 视图：brief 一页 FDE 简报 / risk 跨组风险清单 / checklist <组> 交付前清单 / export 离线门户导出 / bundle 离线交付包 / backup 治理备份 / restore 治理恢复")
    s.add_argument("action", choices=["brief", "risk", "checklist", "export", "bundle", "backup", "restore", "events", "release-notes", "portfolio"], nargs="?", default="brief",
                   help="brief <组> 一页 FDE 简报（缺省）/ risk 跨组风险清单 / checklist <组> 交付前检查清单 / export 离线门户导出 / bundle <组> --out <zip> / bundle sign|verify <zip> / backup --out <zip> / restore <zip> [--dry-run|--apply] [--force] / events [--group G|--all] / release-notes <组> [--out FILE] [--json] / portfolio [--json] [--out FILE]")
    s.add_argument("group", nargs="?", help="brief/risk/checklist/export/bundle 用：Discovery 组名（--all 时可省；bundle verify 时写 verify，bundle sign 时写 sign；restore 时写备份 zip 路径）")
    s.add_argument("arg2", nargs="?", help="bundle verify/sign 用：压缩包路径")
    s.add_argument("--key-file", dest="key_file",
                   help="bundle sign/verify 用：HMAC key 文件（相对协调仓路径或绝对路径）")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="restore 用：只列将写文件（缺省行为，不写盘）")
    s.add_argument("--apply", action="store_true",
                   help="restore 用：真正写回（覆盖内容不同的既有文件需 --force）")
    s.add_argument("--force", action="store_true",
                   help="restore 用：与 --apply 配合，允许覆盖内容不同的既有文件")
    s.add_argument("--group", dest="group_opt", help="risk 只体检该 Discovery 组；checklist/export 组名（可选写法）")
    s.add_argument("--format", dest="fmt", choices=["html", "json", "md"], default="json",
                   help="export 用：输出格式 html / json / md（缺省 json）")
    s.add_argument("--all", action="store_true", dest="all_groups",
                   help="brief/risk 用：汇总 discovery/ 下所有正式组")
    s.add_argument("--out", help="brief/risk 用：把最终输出 UTF-8 写入 FILE（父目录不存在自动建）")
    s.add_argument("--json", action="store_true", help="输出结构化 JSON（fde.brief/v1 或 fde.brief.all/v1）")
    s.set_defaults(func=cmd_fde)

    s = sub.add_parser("take", help="手工领取并准备 worktree（不启动 worker）")
    s.add_argument("task")
    s.add_argument("--agent", required=True)
    s.add_argument("--force", action="store_true",
                   help="机器条件不满足时仍领取（仅 artifacts_on 本机产物卡；"
                        "必须再加 --yes 二次确认，会打印风险并写 chat）")
    s.add_argument("--yes", action="store_true",
                   help="--force 的二次确认：明确接受「结果物不在本机、验收会失败」")
    s.add_argument("--force-deps", dest="force_deps", action="store_true",
                   help="依赖未完成时人工强领：打醒目告警并在 store ops 留 force_deps 标记；"
                        "自动 work 循环不允许（T-0802）")
    s.set_defaults(func=cmd_take)

    s = sub.add_parser("accept", help="接单：领走派给自己的卡（派单—接单模式）")
    s.add_argument("task")
    s.add_argument("--agent", required=True)
    s.set_defaults(func=cmd_accept)

    s = sub.add_parser("submit", help="手工提交：commit/push/verify/result")
    s.add_argument("task")
    s.add_argument("--keep", action="store_true", help="保留 worktree")
    s.add_argument("--note", help="没有 summary.md 时的说明")
    s.add_argument("--pr", action="store_true",
                   help="verify 全绿后向 Gitea/GitLab 自动建 PR（失败不影响提交）")
    s.add_argument("--async", dest="async_submit", action="store_true",
                   help="只 commit+push 任务分支，verify 交给后台进程（T-0492）")
    s.add_argument("--run-job", dest="run_job", default="",
                   help="内部入口：按 job 文件跑后台 verify 并落结果")
    s.set_defaults(func=cmd_submit)

    s = sub.add_parser("pr", help="给已推送的 task/<tid> 建 PR（Gitea/GitLab，可附着结果）")
    s.add_argument("task")
    s.add_argument("--head", help="源分支（默认 task/<task>）")
    s.add_argument("--base", help="目标分支（默认取任务卡 base，缺省 main）")
    s.add_argument("--title")
    s.add_argument("--body")
    s.add_argument("--provider", choices=["gitea", "gitlab", "github", "none"],
                   help="覆盖平台推断（github 请用 gh pr create）")
    s.add_argument("--repo-path", help="代码仓本地路径（默认按任务卡的 repo 找）")
    s.add_argument("--dry-run", action="store_true", help="只显示将创建的 PR")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_pr)

    s = sub.add_parser("lease", help="查看/清理本机租约留底（fencing token）")
    s.add_argument("action", nargs="?", default="list",
                   choices=["list", "show", "clear"])
    s.add_argument("task", nargs="?", help="只看/清理这一张卡")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_lease)

    s = sub.add_parser("dispatch", help="自动分派（能力/负载/依赖/paths 冲突感知）")
    s.add_argument("--apply", action="store_true", help="真正写入；默认 dry-run")
    s.add_argument("--dry-run", action="store_true",
                   help="只输出派/不派原因（默认行为）")
    s.add_argument("--limit", type=int, help="最多分派几张")
    s.add_argument("--agent", help="只分派给这个 agent")
    s.add_argument("--host", help="只分派给这台机器上的 agent（按 agent 配置的 host 字段）")
    s.add_argument("--max-per-repo", "--same-repo-limit", dest="max_per_repo",
                   type=int, default=None,
                   help="同一 repo 里 paths 互相冲突的卡同时在飞的上限"
                        "（默认 1，也可用 HIVE_MAX_PER_REPO；paths 不冲突的卡不受此限）")
                   
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_dispatch)

    s = sub.add_parser("store", help="查看/体检本机 SQLite store（P2）；sync 补写结果队列")
    s.add_argument("action", nargs="?", default="status",
                   choices=["status", "check", "sync"])
    s.add_argument("--task", action="append",
                   help="sync 时只补这些卡（可重复；默认全部）")
    s.add_argument("--dry-run", action="store_true",
                   help="sync 时只列队列，不写 store")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_store)

    s = sub.add_parser("workspace", help="工作区身份与体检（seed / live / unknown）")
    wsub = s.add_subparsers(dest="action")
    ws = wsub.add_parser("status", help="输出 hive.workspace/v1 状态")
    ws.add_argument("--json", action="store_true", help="输出 JSON")
    ws.set_defaults(func=cmd_workspace)
    s.set_defaults(func=cmd_workspace, json=False)

    s = sub.add_parser("doctor", help="检查协调仓库/任务/租约/结果")
    s.add_argument("--all-projects", action="store_true", default=argparse.SUPPRESS,
                   help="一次 fetch 全部项目 ref（等价 HIVE_FETCH_ALL=1）")
    s.add_argument("--fde", action="store_true",
                   help="全部 FDE 组快速体检摘要（fde.doctor/v1；复用 checklist/risk）")
    s.add_argument("--json", action="store_true", help="--fde 用：输出 JSON")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser(
        "repair", help="修 doctor 检出的残留 res 分支 / store 状态分叉（默认 dry-run）")
    s.add_argument("--apply", action="store_true", help="真正执行修复（默认只预演）")
    s.set_defaults(func=cmd_repair)

    s = sub.add_parser(
        "upgrade", help="集群升级：主控发布 / 一键节点升级 / 子节点检索与升级")
    s.add_argument("action", nargs="?", default="status",
                   choices=["status", "check", "apply", "publish", "rollout"],
                   help="status=看本地/主控版本；check=检索可升级；"
                        "apply=执行本机升级；publish=主控发布；"
                        "rollout=主控一键把升级下发到每台节点")
    s.add_argument("--node", action="append", default=None,
                   help="rollout 限定节点（名字或 id，可重复）；默认全部落后节点")
    s.add_argument("--restart", action="store_true",
                   help="rollout 时让各节点升级后自动重启 hived（否则要手工重启才生效）")
    s.add_argument("--yes", action="store_true",
                   help="manual 策略下确认升级")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="apply 只预演，不真的快进")
    s.add_argument("--notes", default="", help="publish 时附带的变更说明")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_upgrade)

    s = sub.add_parser("digest", help="复盘摘要：失败归因 + 慢卡 + 反复重跑的卡（只读）")
    s.add_argument("--days", type=int, default=7, help="只看最近 N 天（默认 7，0=全部）")
    s.add_argument("--out", help="把 markdown 摘要写到这个文件（比如 docs/lessons.md）")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_digest)

    s = sub.add_parser("stats", help="吞吐与成功率统计")
    s.add_argument("--json", action="store_true")
    s.add_argument("--days", type=int, default=0, help="只看最近 N 天完成的结果")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("assign", help="分派任务")
    s.add_argument("task")
    s.add_argument("--agent", required=True)
    s.set_defaults(func=cmd_assign)

    s = sub.add_parser("close", help="关闭任务（有结果记 done，无结果记 closed 作废）")
    s.add_argument("task")
    s.add_argument("--note", "--reason", dest="note", help="为什么关闭（建议写清原因）")
    s.add_argument("--as-done", dest="as_done", action="store_true",
                   help="强制记为完成（即使没有 result）")
    s.add_argument("--as-cancelled", dest="as_cancelled", action="store_true",
                   help="强制记为作废（即使有 result）")
    s.set_defaults(func=cmd_close)

    s = sub.add_parser("reopen", help="把已完成/已作废的卡拉回待领取（人工纠错）")
    s.add_argument("task")
    s.add_argument("--reason", default="", help="为什么重开（写进卡面备注）")
    s.set_defaults(func=cmd_reopen)

    s = sub.add_parser("land", help="把已完成的任务分支合入代码仓 main 并 close")
    s.add_argument("task", nargs="?", help="任务号；配合下面 --all 时可不给")
    s.add_argument("--all", action="store_true", help="合入所有满足条件（依赖在前）的卡")
    s.add_argument("--apply", action="store_true",
                   help="真的推 main；默认只在临时 worktree 里预演")
    s.add_argument("--remote", metavar="NAME",
                   help="从哪个远端取分支、往哪个远端推 main（默认自动："
                        "按 origin → gitcode → github 找分支实际所在的远端）")
    s.add_argument("--json", action="store_true")
    s.add_argument("--note", help="close 时的完成备注")
    s.set_defaults(func=cmd_land)

    s = sub.add_parser("audit", help="审计：比对 agent 的 summary 与真实 diff（合并前看一眼）")
    s.add_argument("task", nargs="?", help="任务号；不给就加 --all")
    s.add_argument("--all", action="store_true", help="审所有已有结果的卡")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("block", help="挂起一张卡（等资源/等外部条件，dispatch 与 worker 都会跳过）")
    s.add_argument("task")
    s.add_argument("--reason", default="", help="为什么挂起（写进完成备注）")
    s.set_defaults(func=cmd_block)

    s = sub.add_parser("unblock", help="解除挂起，回到 ready 或 assigned")
    s.add_argument("task")
    s.add_argument("--reason", default="")
    s.set_defaults(func=cmd_unblock)

    s = sub.add_parser("skill", help="技能注册表：列出/查看/搜索/校验/按能力匹配（读 hiveteam/skills）")
    s.add_argument("action", choices=["list", "show", "search", "verify", "match"])
    s.add_argument("name", nargs="?", default="", help="show：技能 id")
    s.add_argument("--query", default="", help="search：关键词（匹配 id/描述/capability）")
    s.add_argument("--capability", default="", help="search：只列声明了该能力的技能")
    s.add_argument("--owner", default="", help="search：按 owner 过滤")
    s.add_argument("--needs", default="", help="match：逗号分隔的能力清单，如 contract,release")
    s.add_argument("--strict", action="store_true",
                   help="match：有 need 没技能认领时退出 2（给门禁用）")
    s.set_defaults(func=cmd_skill)

    s = sub.add_parser("whoami", help="这台机器是谁：host / agent / abilities / 技能覆盖")
    s.add_argument("--skills", action="store_true", help="附带技能覆盖（读 hiveteam/skills）")
    s.set_defaults(func=cmd_whoami)

    s = sub.add_parser("debate", help="辩论卡型与轮次调度（默认关闭，HIVE_DEBATE=1 开启）")
    s.add_argument("action", choices=["open", "say", "close"],
                   help="open 开辩 / say 发言 / close 裁决")
    s.add_argument("task")
    s.add_argument("--role", default="",
                   help="say：发言角色（必须在卡面 debate.roles 里）；close：裁决人")
    s.add_argument("--round", type=int, default=0,
                   help="say：轮次（默认当前轮，乱序会被拒绝）")
    s.add_argument("--claims", default="", help="say：主张，逗号分隔")
    s.add_argument("--refs", default="",
                   help="say：引用，逗号分隔，前缀 commit:/test:/fixture:")
    s.add_argument("--reason", default="", help="close：结论与理由（必填）")
    s.add_argument("--proposer", default="")
    s.add_argument("--challenger", default="")
    s.add_argument("--synthesizer", default="")
    s.add_argument("--judge", default="")
    s.set_defaults(func=cmd_debate)

    # —— 跨机留言（看板聊天框的命令行入口）——
    s = sub.add_parser("chat", help="跨机留言：给某张卡/某个 agent/所有人留话，或读别人留的")
    chat_sub = s.add_subparsers(dest="chat_action")

    def _chat_scope_args(p, with_since=True):
        p.add_argument("--scope", default="",
                       help="频道：hall（默认）/ task:T-0231 / agent:名字")
        p.add_argument("--task", default="", help="等价于 --scope task:T-xxxx")
        p.add_argument("--agent", default="", help="等价于 --scope agent:名字")
        if with_since:
            p.add_argument("--since", type=float, default=0.0,
                           help="只要比这个 epoch 新的（默认 0 = 全部）")

    cp = chat_sub.add_parser("post", help="发一条留言")
    cp.add_argument("text", nargs="?", default="", help="留言正文（也可用 --file）")
    cp.add_argument("--file", default="", help="从文件读正文（粘长 prompt 用）")
    cp.add_argument("--kind", choices=["note", "question", "answer"],
                    default="note", help="note=说明（默认）/ question=提问 / answer=回答")
    cp.add_argument("--from", dest="sender", default="",
                    help="署名（默认 $HIVE_AGENT，否则 human:cli）")
    _chat_scope_args(cp, with_since=False)
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(func=cmd_chat)

    cl = chat_sub.add_parser("list", help="读留言（默认只读当前频道）")
    _chat_scope_args(cl)
    cl.add_argument("--all", action="store_true", help="不分频道，读全部")
    cl.add_argument("--limit", type=int, default=50, help="最多几条（默认 50）")
    cl.add_argument("--unread", action="store_true",
                    help="只给上次读过之后的新留言（水位记在 ~/.hive/chat-seen.json）")
    cl.add_argument("--mark-read", dest="mark_read", action="store_true",
                    help="读完把水位推到最新")
    cl.add_argument("--json", action="store_true")
    cl.set_defaults(func=cmd_chat)

    cw = chat_sub.add_parser("wait", help="等新留言（最长 --timeout 秒，有就打印并退出）")
    _chat_scope_args(cw)
    cw.add_argument("--all", action="store_true", help="不分频道")
    cw.add_argument("--timeout", type=float, default=120.0, help="最多等多少秒（默认 120）")
    cw.add_argument("--json", action="store_true")
    cw.set_defaults(func=cmd_chat)

    s.set_defaults(func=cmd_chat, chat_action="list", scope="hall", task="",
                   agent="", since=0.0, all=False, limit=50, unread=False,
                   mark_read=False, json=False)

    s = sub.add_parser("status", help="看板")
    s.add_argument("--json", action="store_true")
    s.add_argument("--tenant", default=None,
                   help="只输出该租户（tenants/<t>.json）series 对应的卡；未知租户报错非零")
    s.add_argument("--board", action="store_true",
                   help="--json 时顶层改为 {tasks, board}：board 是派发阶段分组摘要"
                        "（待分配/已推送/已领取/在跑…），不写该标志时保持数组形态向后兼容")
    s.add_argument("--summary", action="store_true",
                   help="只输出摘要字段（id/title/state/repo/priority/owner/"
                        "created_at/finished_at/summary_head/archived），不含 "
                        "verify/result_summary/正文；列表页与后续接口用这个")
    s.add_argument("--include-archived", dest="include_archived",
                   action="store_true",
                   help="摘要通道里带上已归档的冷卡（archived: true）；默认只列热卡")
    s.add_argument("--sync-health", dest="sync_health", action="store_true",
                   help="--json 时顶层改为 {tasks, sync_health, local_stale} 对象"
                        "（默认仍是数组，保持旧看板 Array.isArray 兼容）")
    s.add_argument("--agent", default=None,
                   help="按这台机器算每张卡的机器可领性（T-0601）："
                        "--json 每行多 machine_ok / machine_reasons 两个字段")
    s.add_argument("--all-projects", action="store_true", default=argparse.SUPPRESS,
                   help="一次 fetch 全部项目 ref（等价 HIVE_FETCH_ALL=1）")
    s.add_argument("--fast", action="store_true",
                   help="只读上次快照（秒级），输出带 cache.age_s/stale；"
                        "过期会在后台刷新，默认路径不受影响")
    s.add_argument("--profile", action="store_true",
                   help="stderr 打阶段耗时（cards+sync / rows / render / total）")
    s.add_argument("--refresh-cache", dest="refresh_cache",
                   action="store_true", default=argparse.SUPPRESS,
                   help="内部入口：完整扫描后写快照（后台刷新的子进程用）")
    s.set_defaults(func=cmd_status)

    # —— T-0219：冷热分离 ——
    s = sub.add_parser("archive",
                       help="归档完成超过热窗口的卡到 tasks/archive/YYYY-MM/"
                            "（默认 dry-run，只报告不动文件）")
    s.add_argument("--days", type=int, default=None,
                   help="热窗口天数，默认取 HIVE_ARCHIVE_DAYS 或 14；<=0 表示本次不归档")
    s.add_argument("--apply", action="store_true", help="真归档；默认只报告")
    s.add_argument("--restore", metavar="TID", default=None,
                   help="把一张冷卡搬回 tasks/ 并清掉 archived 标记")
    s.add_argument("--ids", default="",
                   help="只归档这些卡（逗号分隔，如 T-1042,T-1043）；默认全量")
    s.add_argument("--json", action="store_true", help="输出结构化 JSON")
    s.add_argument("--all-projects", action="store_true", default=argparse.SUPPRESS,
                   help="一次 fetch 全部项目 ref（等价 HIVE_FETCH_ALL=1）")
    s.set_defaults(func=cmd_archive)

    s = sub.add_parser("top", help="常驻终端视图：一眼看当前在跑什么（只读，纯标准库）")
    s.add_argument("--once", action="store_true",
                   help="只打印一帧就退出（给测试/脚本用，退出码恒 0）")
    s.add_argument("--width", type=int, default=0,
                   help="固定宽度（默认取终端宽度，最小 60）")
    s.add_argument("--interval", type=float, default=2.0, help="刷新间隔秒数（默认 2）")
    s.add_argument("--no-clear", dest="no_clear", action="store_true",
                   help="不清屏：保留滚动历史，便于复制")
    s.add_argument("--api", default="",
                   help="看板地址（默认 http://127.0.0.1:$HIVE_DASHBOARD_PORT）")
    s.set_defaults(func=cmd_top)

    # —— T-0188：派发流水线的接线命令 ——
    s = sub.add_parser("prompt", help="渲染一张卡的派发指令（markdown 或 json payload）")
    s.add_argument("task", nargs="?", help="任务号，如 T-0184（与 --task 二选一）")
    s.add_argument("--task", dest="task_flag", default=None,
                   help="任务号（兼容旧写法，与位置参数等价，二者取其一）")
    s.add_argument("--agent", help="在指令里追加「领取身份」一行")
    s.add_argument("--format", dest="format", choices=["markdown", "json"],
                   default="markdown",
                   help="markdown=给人看；json=单行 JSON payload（脚本直接 json.loads）")
    s.add_argument("--clip", action="store_true",
                   help="打印并复制到系统剪贴板（失败只警告，不改退出码）")
    s.set_defaults(func=cmd_prompt)

    s = sub.add_parser("dispatch-mark",
                       help="给任务卡打「已推送给 X」标记（不改变 state，仍是 ready）")
    s.add_argument("task", nargs="?")
    s.add_argument("--task", dest="task_flag", default=None,
                   help="任务号（与位置参数等价，二者取其一）")
    s.add_argument("--agent", help="推送给哪个 agent（与 --clear 互斥）")
    s.add_argument("--clear", action="store_true", help="清空推送标记（置 None）")
    s.set_defaults(func=cmd_dispatch_mark)

    s = sub.add_parser("dash", aliases=["dashboard"],
                       help="看板服务：ensure=没起就起（默认）/ start / stop / restart / status / url")
    s.add_argument("action", nargs="?", default="ensure",
                   choices=["ensure", "start", "stop", "restart", "status", "url"])
    s.add_argument("--port", type=int, default=None, help="覆盖端口（默认 $HIVE_DASHBOARD_PORT 或 8787）")
    s.add_argument("--interval", type=int, default=None, help="状态刷新间隔秒数")
    s.add_argument("--wait", type=float, default=5.0, help="ensure 时最多等多久就绪（秒）")
    s.add_argument("--host", default=None,
                   help="绑定地址（默认 0.0.0.0，局域网可访问；收回本机写 127.0.0.1；"
                        "也可用 $HIVE_DASHBOARD_HOST）")
    s.set_defaults(func=cmd_dash)

    s = sub.add_parser("ports", help="端口规划：查看默认/当前生效端口并可选体检占用")
    s.add_argument("--json", action="store_true")
    s.add_argument("--check", action="store_true", help="尝试绑定本机端口，检查占用")
    s.add_argument("--host", default="127.0.0.1", help="体检绑定地址（默认 127.0.0.1）")
    s.set_defaults(func=cmd_ports)

    s = sub.add_parser("retry", help="重试任务（清掉结果与租约）")
    s.add_argument("task")
    s.add_argument("--agent")
    s.add_argument("--fresh", action="store_true", help="从 main 重来，不续用 task 分支")
    s.set_defaults(func=cmd_retry)

    s = sub.add_parser("unassign", aliases=["requeue"],
                       help="把任务强制退回未分配（ready 池，清空 owner；不受熔断限制）")
    s.add_argument("task")
    s.add_argument("--reason", default="", help="为什么退回（写进卡面备注）")
    s.set_defaults(func=cmd_unassign)

    s = sub.add_parser("bounce",
                       help="误领退出：只清 claim 租约与 store 占位，"
                            "不 fetch、不删 worktree/结果物（T-0602）")
    s.add_argument("task")
    s.add_argument("--reason", required=True,
                   help="为什么领错了（写进卡面备注与 task:<tid> 的 chat）")
    s.add_argument("--agent", help="谁在退（默认 $HIVE_AGENT）；必须是当前 owner")
    s.add_argument("--controller", action="store_true",
                   help="总控视角：允许退别人持有的卡")
    s.set_defaults(func=cmd_bounce)

    s = sub.add_parser("shelve", help="搁置：释放租约/结果/进度/信号，退出派发池，但保留卡面")
    s.add_argument("task")
    s.add_argument("--reason", default="", help="为什么现在做不了（写进卡面备注）")
    s.set_defaults(func=cmd_shelve)

    s = sub.add_parser("unshelve", aliases=["resume"],
                       help="取消搁置：放回待领取，或 --spawn-new 另立一张新卡")
    s.add_argument("task")
    s.add_argument("--reason", default="", help="为什么现在能做了（写进卡面备注）")
    s.add_argument("--spawn-new", action="store_true",
                   help="以搁置卡为模板另立新卡（原卡保持搁置，之后可 close）")
    s.add_argument("--title", default="", help="--spawn-new 时给新卡的标题")
    s.set_defaults(func=cmd_unshelve)

    s = sub.add_parser("result", help="查看任务结果")
    s.add_argument("task")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_result)

    s = sub.add_parser("gc", help="回收过期租约")
    s.add_argument("--minutes", type=int, default=180)
    s.set_defaults(func=cmd_gc)

    s = sub.add_parser("watchdog",
                       help="看门狗：回收死掉/孤儿/僵尸的 in-flight 卡（默认 dry-run）")
    s.add_argument("--minutes", type=int, default=None,
                   help="租约过期超过这么久（分钟）才回收；不传按任务复杂度自动给宽限，"
                        "显式传 0 = 立刻回收（旧行为）")
    s.add_argument("--orphan-grace", dest="orphan_grace", type=int, default=30,
                   help="assigned 但一直没 claim 超过这么久（分钟）才回收，默认 30（刚分派的卡在 grace 内不回收）")
    s.add_argument("--apply", action="store_true", help="真回收；默认只报告")
    s.add_argument("--json", action="store_true", help="输出结构化 JSON")
    s.set_defaults(func=cmd_watchdog)

    s = sub.add_parser("orchestrate",
                       help="总控进程：循环跑 看门狗→分派→合入→体检，替代人工 drive（默认常驻）")
    s.add_argument("--interval", type=int, default=60, help="每轮间隔秒数，默认 60")
    s.add_argument("--once", action="store_true", help="只跑一轮就退")
    s.add_argument("--iterations", type=int, default=None, help="跑满 N 轮就退")
    s.add_argument("--no-dispatch", action="store_true", help="关闭自动分派阶段")
    s.add_argument("--no-land", action="store_true", help="关闭自动合入阶段")
    s.add_argument("--no-watchdog", action="store_true", help="关闭看门狗回收阶段")
    s.add_argument("--no-doctor", action="store_true", help="关闭体检阶段")
    s.add_argument("--no-sync", action="store_true", help="关闭代码仓同步阶段")
    s.add_argument("--dispatch-limit", dest="dispatch_limit", type=int, default=None,
                   help="每轮最多分派几张（默认不限制）")
    s.add_argument("--max-land", dest="max_land", type=int, default=None,
                   help="每轮最多合入几张（默认不限制）")
    s.add_argument("--watchdog-minutes", dest="watchdog_minutes", type=int, default=180,
                   help="看门狗判定 stale 的租约过期阈值（分钟），默认 180")
    s.add_argument("--orphan-grace", dest="orphan_grace", type=int, default=45,
                   help="看门狗回收孤儿的宽限（分钟），默认 45（刚分派的卡不会被误杀）")
    s.add_argument("--stop-file", dest="stop_file", default=None,
                   help="每轮开始检查该文件，存在就优雅退出")
    s.add_argument("--json", action="store_true", help="每轮打印 tick 摘要 JSON")
    s.set_defaults(func=cmd_orchestrate)

    s = sub.add_parser("llm", help="LLM 总控：用 controller MCP 工具面让 LLM 逐轮决策")
    s.add_argument("--agent", default="controller", help="总控 agent 名（默认 controller）")
    s.add_argument("--mcp", action="store_true",
                   help="走真正的 MCP stdio 客户端（spawn mcp_server.py），默认 in-process 复用")
    s.add_argument("--llm", choices=["openai", "heuristic"], default="heuristic",
                   help="决策后端：openai=真 LLM；heuristic=无 key 回退（默认）")
    s.add_argument("--model", default=None, help="覆盖 ${OPENAI_MODEL}")
    s.add_argument("--base-url", default=None, help="覆盖 ${OPENAI_BASE_URL}")
    s.add_argument("--api-key", default=None, help="覆盖 ${OPENAI_API_KEY}")
    s.add_argument("--apply", action="store_true", help="真改 main（默认只预演）")
    s.add_argument("--max-iter", type=int, default=12, help="最多决策几轮")
    s.add_argument("--stop-file", dest="stop_file", default=None,
                   help="出现该文件就停止循环")
    s.add_argument("--once", action="store_true", help="只跑一轮决策就退")
    s.set_defaults(func=cmd_llm)

    s = sub.add_parser("prune", help="清理代码仓里已合并的 task/verify 分支（默认 dry-run）")
    s.add_argument("--repo", help="只清这个代码仓（默认：agent 登记的所有）")
    s.add_argument("--coord", action="store_true",
                   help="协调仓模式：清已归档且已合并的 task/*、res/* 分支（默认 dry-run）")
    s.add_argument("--apply", action="store_true", help="真删；默认只列计划")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser("sync-repos",
                       help="把本机代码仓同步到 origin 主线（只快进；路径不猜，歧义会问）")
    s.add_argument("--repo", help="只同步这一个代码仓（默认：本机解析到的所有）")
    s.add_argument("--json", action="store_true", help="输出结构化 JSON")
    s.add_argument("--no-prompt", action="store_true",
                   help="即使终端也不问路径（脚本/定时任务用）")
    s.set_defaults(func=cmd_sync_repos)

    s = sub.add_parser(
        "autoupdate",
        help="自愈式自动更新：修陈旧 git 锁 → 快进 → 需要时重启看板（可装定时任务）")
    s.add_argument("--json", action="store_true", help="输出结构化 JSON")
    s.add_argument("--restart", action="store_true",
                   help="看板运行时代码比进程新（或没在跑）时，后台独立会话重启它")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="只预演：不修锁、不快进、不重启、不写状态")
    s.add_argument("--status", action="store_true",
                   help="只打印上一次 autoupdate 的结果，不干活")
    s.add_argument("--install-cron", dest="install_cron", action="store_true",
                   help="装成用户级 cron 定时任务（每 --every-min 分钟一次）")
    s.add_argument("--uninstall-cron", dest="uninstall_cron",
                   action="store_true", help="删掉 autoupdate 的 cron 行")
    s.add_argument("--every-min", dest="every_min", type=int,
                   default=5, help="定时任务间隔分钟（默认 5）")
    s.set_defaults(func=cmd_autoupdate)

    s = sub.add_parser("claim", help="手工领取")
    s.add_argument("task")
    s.add_argument("--agent", required=True)
    s.add_argument("--force-deps", dest="force_deps", action="store_true",
                   help="依赖未完成时人工强领：打醒目告警并在 store ops 留 force_deps 标记；"
                        "自动 work 循环不允许（T-0802）")
    s.set_defaults(func=cmd_claim)

    s = sub.add_parser("mcp", help="启动 MCP server（stdio），让 agent 通过 MCP 查/领/交/终止任务")
    s.add_argument("action", nargs="?", default=None, choices=["connect"],
                   help="connect=连接到本机 hived 8790（stdio 桥）")
    s.add_argument("--agent", default=os.environ.get("HIVE_AGENT", ""),
                   help="以哪个 agent 的身份运行（默认 $HIVE_AGENT）")
    s.add_argument("--dir", dest="mcp_dir", default=None,
                   help="协调仓库路径；不给就用 ~/.hive/clones/mcp-<agent>（独占 clone）")
    s.add_argument("--source", help="自动建 clone 时从哪拷（默认 hive 工具仓本体）")
    s.add_argument("--role", default=os.environ.get("HIVE_ROLE", "worker"),
                   choices=["worker", "controller"],
                   help="worker=只能操作自己的卡；controller=总控，会改动 main")
    s.add_argument("--connect", action="store_true",
                   help="不启 stdio server，改为连接本机 hived 的 8790（stdio 桥）")
    s.add_argument("--stdio", action="store_true",
                   help="与 connect 一起用（兼容文档里的 hive mcp connect --stdio）")
    s.add_argument("--url", default=os.environ.get("HIVE_MCP_URL",
                                                   "http://127.0.0.1:8790/mcp"),
                   help="--connect 的目标 URL")
    s.add_argument("--token", default=os.environ.get("HIVE_MCP_TOKEN", ""),
                   help="--connect 的 agent token（或用 $HIVE_MCP_TOKEN）")
    s.add_argument("--selftest", action="store_true",
                   help="只自检：打印工具清单 + 可粘贴的 MCP 配置，退出码 0 表示工具面完整")
    s.add_argument("--json", action="store_true",
                   help="配合 --selftest：输出 {ok, tools, missing, config}")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser(
        "cluster", aliases=["daemon"],
        help="常驻集群/hived：自动发现/注册/主节点选举；daemon 别名默认带 MCP HTTP")
    s.add_argument("action", nargs="?", default="status",
                   choices=["serve", "start", "stop", "restart", "ensure",
                            "status", "peers", "events", "sync", "join", "leave",
                            "discover", "watch", "leader", "promote", "prefer",
                            "priority"])
    s.add_argument("--node", default=None,
                   help="leader/promote/prefer 的目标节点（名字或 id，默认本机）")
    s.add_argument("--leader", action="store_true",
                   help="start/restart 时把本机设为首选主控（重启后自动拿回主控权）")
    s.add_argument("--clear", action="store_true",
                   help="prefer --clear：清除本机的首选主控设置")
    s.add_argument("--priority", type=int, default=None,
                   help="主控优先级（OSPF 式 0-255：默认 1，值大者优先，"
                        "0 = 放弃竞选资格）。"
                        "serve/start 时设定；cluster priority --priority N 改本机")
    s.add_argument("--no-restart", action="store_true",
                   help="cluster priority 改完不自动重启本机节点")
    s.add_argument("seed_url", nargs="?", help="join 的目标（HOST:PORT 或 URL）")
    s.add_argument("--port", type=int, default=None, help="HTTP 端口（默认 8788）")
    s.add_argument("--host", default=None, help="HTTP 绑定地址（默认 0.0.0.0）")
    s.add_argument("--advertise", default=None,
                   help="对外公布地址（默认自动猜局域网 IP）")
    s.add_argument("--name", default=None, help="节点名（默认 hostname）")
    s.add_argument("--seed", action="append", default=None,
                   help="静态种子节点，可重复；HOST:PORT 或 URL")
    s.add_argument("--discovery-port", type=int, default=None,
                   help=f"UDP 发现端口（默认 {CLUSTER_DISCOVERY_DEFAULT_PORT}）")
    s.add_argument("--no-discover", action="store_true", help="关闭 UDP 广播发现")
    s.add_argument("--state-dir", default=None,
                   help="集群状态目录（默认 ~/.hive/cluster 或 $HIVE_CLUSTER_STATE）")
    s.add_argument("--token", default=None,
                   help="共享 token（也可用 $HIVE_CLUSTER_TOKEN；跨机建议必配）")
    s.add_argument("--lease-grace", type=float, default=None,
                   help="新主上任后租约恢复宽限秒数（默认 120）")
    s.add_argument("--no-elect", action="store_true",
                   help="observer：不参选、不投票（verify-only 机器用）")
    s.add_argument("--no-sync", action="store_true",
                   help="关闭本机 repo.updated 代码同步")
    s.add_argument("--mcp", action="store_true",
                   help="启动本机 MCP HTTP 入口（127.0.0.1:8790）")
    s.add_argument("--no-mcp", action="store_true", help="不启动 MCP HTTP 入口")
    s.add_argument("--mcp-port", type=int, default=None,
                   help="MCP HTTP 端口（默认 8790）")
    s.add_argument("--mcp-bind", default=None,
                   help="MCP 绑定地址（默认 127.0.0.1）")
    s.add_argument("--store", action="store_true",
                   help="启用本地 SQLite store（P2）")
    s.add_argument("--no-store", action="store_true", help="关闭 store")
    s.add_argument("--claim-backend", choices=["git", "store"], default=None,
                   help="claim 走 Git（默认）或 store（P2）")
    s.add_argument("--coordinator", action="store_true",
                   help="leader 在 hived 内跑单轮 orchestrate（P2b；默认关）")
    s.add_argument("--since", type=int, default=0, help="events/watch 的起始序号")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_cluster)

    s = sub.add_parser("work", help="worker 主循环")
    s.add_argument("--agent", required=True)
    s.add_argument("--once", action="store_true")
    s.add_argument("--interval", type=int, default=30)
    s.add_argument("--keep", action="store_true", help="保留 worktree 便于排查")
    s.add_argument("--state-dir")
    s.add_argument("--max-concurrency", type=int, default=None,
                   help="worker 内并行跑卡的上限（默认取 agent 配置 max_concurrency）")
    s.add_argument("--pr", action="store_true",
                   help="推送 task/<tid> 后自动向 Gitea/GitLab 建 PR（失败不影响任务）")
    s.add_argument("--no-cluster", action="store_true",
                   help="不自动拉起本机集群（默认会拉起，秒级同步进度/租约）")
    s.add_argument("--all-projects", action="store_true", default=argparse.SUPPRESS,
                   help="一次 fetch 全部项目 ref（等价 HIVE_FETCH_ALL=1）")
    s.set_defaults(func=cmd_work)

    s = sub.add_parser("external", help="外网提交中继（FDE v0.7，不自动合入）")
    esub = s.add_subparsers(dest="external_action", required=True)
    ep = esub.add_parser("pull", help="拉取 pending 外网提交到 inbox/external/<id>/")
    ep.add_argument("--from-dir", dest="from_dir", default="",
                    help="手动导出目录（<id>.zip+<id>.json 或 <id>/submission.zip+metadata.json）")
    ep.add_argument("--url", default="", help="hiveteam 网关 base URL（admin API）")
    ep.add_argument("--token-file", dest="token_file", default="",
                    help="admin 明文 token 文件（URL 模式必填，不打印）")
    ep.add_argument("--submission", default="", help="只拉取指定 submission_id")
    ep.add_argument("--json", action="store_true")
    ep.set_defaults(func=cmd_external)
    el = esub.add_parser("list", help="列出已导入的外网提交")
    el.add_argument("--json", action="store_true")
    el.set_defaults(func=cmd_external)
    es = esub.add_parser("show", help="查看单个已导入提交 metadata")
    es.add_argument("submission_id")
    es.add_argument("--json", action="store_true")
    es.set_defaults(func=cmd_external)
    et = esub.add_parser("trial", help="临时 clone 到声明 base 应用提交并跑卡面 verify")
    et.add_argument("submission_id")
    et.add_argument("--card", default="", help="覆盖使用的 hive 任务卡（默认用提交卡号）")
    et.add_argument("--keep", action="store_true", help="保留临时 worktree 供排查")
    et.add_argument("--repo", default="", help="代码仓路径（默认按卡面 repo 本机解析）")
    et.add_argument("--timeout", type=int, default=600, help="单条 verify 超时秒数（默认 600）")
    et.add_argument("--json", action="store_true")
    et.set_defaults(func=cmd_external)

    rp = sub.add_parser(
        "remotes", help="多远端 main 对齐：status/sync（默认 dry-run，仅快进）")
    rsub = rp.add_subparsers(dest="remotes_action", required=True)
    for act, hlp in (("status", "比较本地/各远端 main（只读）"),
                     ("sync", "把本地 main 快进推送到落后的远端（默认 dry-run）")):
        rr = rsub.add_parser(act, help=hlp)
        rr.add_argument("--repo", dest="repo_name", default="",
                        help="代码仓名（hive/hiveteam/lightmem/lightharness 等本机映射）")
        rr.add_argument("--dir", dest="repo_dir", default="",
                        help="任意 git 仓库路径（与 --repo 二选一）")
        if act == "sync":
            rr.add_argument("--apply", action="store_true",
                            help="对落后且可快进的远端执行 git push（拒绝 force/分叉）")
        rr.add_argument("--json", action="store_true")
        rr.set_defaults(func=cmd_remotes)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    # T-0604：--all-projects 可以在全局位置，也可以挂在具体子命令后；
    # 统一翻译成 fetch 层认识的环境变量，命令实现不必各自传参。
    if getattr(args, "all_projects", False):
        os.environ["HIVE_FETCH_ALL"] = "1"
    _dashboard_autostart(args)
    try:
        rc = args.func(args)
        # mcp 这类长驻子命令会自己返回退出码，其余子命令返回 None 当 0
        return rc if isinstance(rc, int) else 0
    except HiveError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        # 例如 `hive status | head`：安静退出，别打 traceback
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
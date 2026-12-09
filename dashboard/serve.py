#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""蜂巢 Hive 看板的零依赖静态服务器。

用法：
    python3 serve.py --status sample-status.json --port 8787

只使用 Python 3 标准库：argparse / json / pathlib / http.server / sys / urllib.parse。
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

BASE_DIR = Path(__file__).resolve().parent
HIVE_ROOT = BASE_DIR.parent  # dashboard 的上一级就是 hive 仓库根

# 端口默认值的唯一来源（与 hive.py / hive_cluster.py 共用同一份）。
if str(HIVE_ROOT) not in sys.path:
    sys.path.insert(0, str(HIVE_ROOT))
try:
    from hive_ports import (
        DASHBOARD_PORT as DEFAULT_DASHBOARD_PORT,
        DASHBOARD_HOST as DEFAULT_DASHBOARD_HOST,
        DASHBOARD_HOST_ENV as DASHBOARD_HOST_ENV,
        CLUSTER_HTTP_PORT as CLUSTER_DEFAULT_PORT,
        CLUSTER_HTTP_ENV as CLUSTER_PORT_ENV,
    )
except ImportError:  # pragma: no cover - 单独拷走 dashboard 时的兜底
    DEFAULT_DASHBOARD_PORT = 8787
    DEFAULT_DASHBOARD_HOST = "0.0.0.0"
    DASHBOARD_HOST_ENV = "HIVE_DASHBOARD_HOST"
    CLUSTER_DEFAULT_PORT = 8788
    CLUSTER_PORT_ENV = "HIVE_CLUSTER_PORT"

# 子进程「无窗」（T-0206）：refresh_loop 每 --refresh-interval（默认 30s）跑一次
# `hive status --json`，不给 CREATE_NO_WINDOW 就会每 30 秒闪一次黑窗。
# T-0538：周期刷新路径要的是「真·无控制台」——CREATE_NO_WINDOW 只藏窗口、仍建
# conhost；DETACHED_PROCESS 不建 conhost，且 stdout 走管道照常捕获。
try:
    from hive_compat import DETACHED_ENV, no_window_kwargs
except ImportError:  # pragma: no cover - 单独拷走 dashboard 时的兜底
    DETACHED_ENV = "HIVE_DETACHED_SUBPROCESS"

    def no_window_kwargs(detached=False):
        if os.name != "nt":
            return {}
        name = "DETACHED_PROCESS" if detached else "CREATE_NO_WINDOW"
        flag = getattr(subprocess, name, 0)
        return {"creationflags": flag} if flag else {}

# 系统级核心配置：Hub 地址 + 集中式仓库列表，与 agents/<name>.json 共同构成 hive 配置
HIVE_CONFIG_PATH = HIVE_ROOT / "hive-config.json"

AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
AGENT_MODES = ("exec", "verify", "manual", "accept")


def _as_str_list(v):
    """abilities / capabilities：列表或逗号字符串 → 去空白字符串数组。"""
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return []


def _iso_now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

# 静态文件白名单：路径 -> (文件名, MIME)。不在白名单里的一律 404，天然防目录穿越。
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/sample-status.json": ("sample-status.json", "application/json; charset=utf-8"),
}

# T-0538：`ci.json` 是 scripts/ci-check.sh 生成、且被 .gitignore 忽略的运行时产物，
# 新机器/新 worktree 里天然没有它。走专用接口，缺数据时返回 200 空 JSON，
# 不再落到静态文件的 500 分支（前端每 30s 请求一次，日志曾刷 1700+ 条 500）。
API_CI = "/ci.json"

API_PATH = "/api/status"
API_PROJECTS = "/api/projects"
API_CONFIG = "/api/config"
API_TASK = "/api/task"
API_PUSH = "/api/push"
API_CLUSTER = "/api/cluster"
API_DISPATCH_PROMPT = "/api/dispatch-prompt"
API_CHAT = "/api/chat"
API_PLANS = "/api/plans"
API_SERIES = "/api/series"
API_UPGRADE = "/api/upgrade"
API_SESSION = "/api/session"

# ---- 看板聊天框（跨机留言）----
# 真身住在集群（每个节点 ~/.hive/cluster/chat.jsonl + 2 秒增量同步），
# 看板只是它的一个前端。集群没跑时降级到 hive/chat/chat.jsonl，
# 保证「本机单人也能留言」，等集群起来不影响已有留言。
CHAT_SCOPE_RE = re.compile(r"^(hall|task:T-\d{3,6}|agent:[A-Za-z0-9._-]{1,64})$")
CHAT_MAX_TEXT = 8000
CHAT_KINDS = ("note", "question", "answer")

# 任务卡目录：默认就是协调仓根的 tasks/；测试可以替换这个模块级变量指向临时目录。
TASKS_DIR = HIVE_ROOT / "tasks"
# agent 登记目录：默认协调仓根的 agents/；测试同样可以替换（T-0605）。
AGENTS_DIR = HIVE_ROOT / "agents"
# 派发接口的任务号必须严格是 T-四位数字：这里比 /api/push 的 TID_RE 更严，
# 因为接口会把任务号直接拼进文件名（TID_RE 允许 `../`，拼路径就成了穿越口子）。
DISPATCH_TID_RE = re.compile(r"^T-\d{4}$")
DISPATCH_FORMATS = ("markdown", "json")
CONFIG_PATH = BASE_DIR / "settings.json"
NO_STORE = "no-store, no-cache, must-revalidate, max-age=0"
# T-0736：小于这个体积不值得压（几百字节的确认响应压了反而更慢）。
GZIP_MIN_BYTES = 512


def body_etag(body):
    """响应体指纹（强 ETag）：同一份快照重复拉取应命中 304。"""
    return '"%s"' % hashlib.sha1(body).hexdigest()[:20]

# ---- 项目命名空间（T-0603）在看板侧的投影（T-0605）----
# 卡面 → 项目：tasks/T-x.md 属 default，tasks/<slug>/T-x.md 属 <slug>。
# `hive status --json` 的行里没有 project 字段，所以看板自己扫一遍 tasks/
# 建 tid → 项目索引；索引按目录 mtime + 短 TTL 缓存，每 15s 一次的
# /api/status 不必重新 stat 几百个文件。过滤只在响应层做（快照仍是全量），
# 每张卡的字段一个都不动，只是集合变小。
DEFAULT_PROJECT = "default"
PROJECT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_PROJECT_INDEX_CACHE = {"key": None, "at": 0.0, "index": {}}
_PROJECT_INDEX_TTL = 5.0


def scan_project_index(tasks_dir=None):
    """扫 tasks/ 得到 {tid: 项目名}；坏目录/无权限返回空表（看板照常开）。"""
    base = Path(tasks_dir or TASKS_DIR)
    index = {}
    try:
        for p in base.glob("*.md"):
            index[p.stem] = DEFAULT_PROJECT
        for d in base.iterdir():
            if not d.is_dir() or d.name in ("archive", DEFAULT_PROJECT):
                continue
            if not PROJECT_SLUG_RE.match(d.name):
                continue
            for p in d.glob("*.md"):
                index[p.stem] = d.name
    except OSError:
        return index
    return index


def project_index(tasks_dir=None):
    """带缓存的 tid → 项目索引；目录 mtime 变了立即重扫，否则 5s 内复用。"""
    base = Path(tasks_dir or TASKS_DIR)
    try:
        st = base.stat()
        key = (str(base), st.st_mtime_ns)
    except OSError:
        key = (str(base), None)
    cached = _PROJECT_INDEX_CACHE
    now = time.time()
    if cached["key"] == key and (now - cached["at"]) < _PROJECT_INDEX_TTL:
        return cached["index"]
    index = scan_project_index(base)
    cached.update({"key": key, "at": now, "index": index})
    return index


def project_of_tid(tid, index=None):
    """一张卡属于哪个项目；索引里没有（测试造的行 / 旧快照）按 default 算。"""
    index = project_index() if index is None else index
    return index.get(str(tid), DEFAULT_PROJECT)


def row_project(row, index=None):
    """行上显式带了合法 project 就以它为准（新快照），否则回退到磁盘索引。"""
    row = row if isinstance(row, dict) else {}
    proj = str(row.get("project") or "").strip()
    if PROJECT_SLUG_RE.match(proj):
        return proj
    return project_of_tid(row.get("id"), index)


def local_agent_projects(agents_dir=None):
    """本机已登记 agent 声明的 projects 并集；没人声明就退化为 ['default']。"""
    base = Path(agents_dir or AGENTS_DIR)
    out = []
    try:
        files = sorted(base.glob("*.json"))
    except OSError:
        files = []
    for p in files:
        if p.name == ".gitkeep":
            continue
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        vals = cfg.get("projects") if isinstance(cfg, dict) else None
        if isinstance(vals, str):
            vals = [x.strip() for x in vals.split(",") if x.strip()]
        if not isinstance(vals, list):
            continue
        for v in vals:
            name = str(v).strip()
            if PROJECT_SLUG_RE.match(name) and name not in out:
                out.append(name)
    return out or [DEFAULT_PROJECT]


def known_projects(agents_dir=None):
    """所有已知项目：磁盘上出现过的 + 本机 agent 声明的 + default。"""
    names = {DEFAULT_PROJECT}
    names.update(project_index().values())
    names.update(local_agent_projects(agents_dir))
    return sorted(names)


def parse_project_query(query):
    """解析项目过滤参数 → (mode, names)。

    * ``?all=1`` / ``?project=*`` → ("all", [])      全量视图（与升级前一致）
    * ``?project=a&project=b`` / ``?project=a,b`` → ("selected", [a, b])
    * 不带参数 → ("local", 本机 agent projects 并集)
    """
    names = []
    for item in (query.get("project") or []):
        for part in str(item).split(","):
            part = part.strip()
            if part:
                names.append(part)
    all_flag = str((query.get("all") or [""])[0]).strip().lower() in (
        "1", "true", "yes", "on")
    if all_flag or "*" in names:
        return "all", []
    if names:
        return "selected", names
    return "local", local_agent_projects()


def project_filter_set(mode, names):
    """把 (mode, names) 收敛成项目的集合；selected 里的非法名不匹配任何卡。"""
    if mode == "all":
        return None
    wanted = {n for n in names if PROJECT_SLUG_RE.match(n)}
    if not wanted and mode == "local":
        wanted = {DEFAULT_PROJECT}
    return wanted


def filter_rows(rows, mode, names):
    """按项目过滤快照行（不改行内字段，只筛集合）。"""
    wanted = project_filter_set(mode, names)
    if wanted is None:
        return list(rows)
    index = project_index()
    return [r for r in rows if isinstance(r, dict)
            and row_project(r, index) in wanted]


def board_from_rows(rows):
    """过滤后的 board 摘要：与 dispatch_tracking.summarize_board 同口径。

    快照里带的 board 是**全量**的卡面摘要；视图过滤后如果原样透传，
    顶栏的「待分配 / 在跑」计数就和列表对不上了。这里只用行上已有的
    stage / owner / dispatched_to 重算，字段形态与原函数保持一致。
    """
    counts = {}
    by_stage = {}
    by_agent = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("id"))
        stage = str(r.get("stage") or "pending")
        by_stage.setdefault(stage, []).append(tid)
        counts[stage] = counts.get(stage, 0) + 1
        agent = r.get("dispatched_to") or r.get("owner")
        if agent:
            by_agent.setdefault(str(agent), []).append(tid)
    out = {"total": len(rows), "counts": counts}
    for stage, tids in by_stage.items():
        out[stage] = sorted(tids)
    if by_agent:
        out["by_agent"] = {a: sorted(tids) for a, tids in sorted(by_agent.items())}
    return out

# 任务操作代理：后端调用 hive CLI 真正执行（前端按钮 -> 这里 -> python3 hive.py）
HIVE_PY = HIVE_ROOT / "hive.py"
# 单条 hive 操作超时（秒）的默认值。gitea 慢时 `hive status --json`（含 T-0353
# 的 autosync fetch）实测 132s、带 verify 的 submit 约 150s —— 120s 会把本会成功
# 的慢命令直接腰斩，刷新循环于是每拍超时、看板停在旧快照（2026-11-16 实际
# 发生过）。可配置，优先级沿用 hive 的「环境变量 > 配置文件 > 默认值」：
#   HIVE_DASH_OP_TIMEOUT=300               # 环境变量（服务管理器用）
#   dashboard/settings.json 的 op_timeout_s  # 配置文件（POST /api/config 可改）
# refresh_loop / _refresh_status 每次调用现读，改 settings.json 无需重启看板。
HIVE_OP_TIMEOUT_DEFAULT = 300


def _hive_op_timeout() -> int:
    """单条 hive CLI 操作的超时上限（秒）。"""
    raw = (os.environ.get("HIVE_DASH_OP_TIMEOUT") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return HIVE_OP_TIMEOUT_DEFAULT
    val = cfg.get("op_timeout_s") if isinstance(cfg, dict) else None
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        return int(val)
    return HIVE_OP_TIMEOUT_DEFAULT

# 集群升级要 fetch 整个协调仓再 ff 合并，给更长的超时。
UPGRADE_TIMEOUT = 300
# 主控一键下发要逐台等待；给一个更宽的总上限（秒）。
UPGRADE_ROLLOUT_TOTAL_TIMEOUT = 1800
# 看板能触发的升级动作（status 走 GET，不在这里）
# rollout = 主控一键把升级下发到每台落后节点（子节点没有这个动作）
UPGRADE_POST_ACTIONS = ("check", "apply", "publish", "rollout")
# 子进程一律走 UTF-8：Windows 下子进程 stdout 默认 cp936，`hive status --json` 碰到
# ✓ / 全角符号会以 UnicodeEncodeError 退出（rc=1、stdout 空），状态文件于是一直写不出来，
# 看板就永远停在旧快照或 503。三个平台用同一套环境变量最省事。
PYTHON_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
# T-0538：看板拉起的 hive CLI 内部那些走 `no_window_kwargs()` 的 git 一律改用
# DETACHED_PROCESS（不建 conhost）。顶层 CLI 本身仍用 CREATE_NO_WINDOW 保留一个
# 隐藏控制台，供 `_git_live` 这类不带 flag 的 git 继承——实测顶层若改成 DETACHED，
# 这些 git 反而会新建可见控制台（T-0206 复发）。环境变量随子进程继承。
DETACHED_PYTHON_ENV = {**PYTHON_ENV, DETACHED_ENV: "1"}
# 用当前解释器，别硬编码 python3：Windows 上 python3 常常是 Store 的 App 别名存根
PYTHON = sys.executable or "python3"


def hive_argv(*args):
    """拼一条 hive CLI 的子进程命令行（统一解释器 + 协调仓根目录）。"""
    return [PYTHON, str(HIVE_PY), "--dir", str(HIVE_ROOT), *args]


# 看板按钮暴露的操作。shelve/unshelve/respawn 是「搁置」三件套：封存、放回、
# 另立新卡。它们会释放或重建派发资源，一律只许 controller 角色做。
TASK_ACTIONS = ("close", "retry", "unassign", "reopen",
                "shelve", "unshelve", "respawn")
TID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")  # 任务号允许字符
SHELF_TITLE_MAX = 200                                    # 另立新卡的标题长度上限
SHELF_ACTIONS = ("shelve", "unshelve", "respawn")

# ---- 写操作鉴权（复用 mcp_auth 的本机 token 表）----
#
# 看板默认只听 127.0.0.1：本机就是身份边界，写操作直接放行（与老行为一致，
# 不至于一升级就所有按钮 401）。一旦 --host 0.0.0.0（让别的机器/手机看），
# 写操作**必须**带 token，否则只能读。判定口径：
#   * HIVE_DASH_AUTH=off   显式关闭（自建内网也接受风险时用）
#   * HIVE_DASH_AUTH=on     任何来源都要 token
#   * HIVE_DASH_AUTH=auto   默认：非 loopback 绑定 → 要 token
# token 来源（依次尝试）：Authorization: Bearer / X-Hive-Token / hive_token cookie。
# cookie 由 POST /api/login 写入（HttpOnly，长效；SameSite=Lax 让「从别的页面点链接
# 打开看板」也能带上，同时挡掉跨站 POST）。登录态由 GET /api/session 自检。
AUTH_MODE_ENV = "HIVE_DASH_AUTH"
COOKIE_NAME = "hive_token"
LOGIN_PATH = "/api/login"
LOGOUT_PATH = "/api/logout"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")

# 登录态保留多久（天）。默认 30 天：`hive agent enroll` 生成的 token 本身没有过期
# 时间，除非人工轮换（轮换会吊销旧 token，此时 /api/session 会返回未登录）。
# 设 0 表示「会话 cookie」——关掉浏览器就失效，适合共用机器。
# 上限 365 天，避免写错一个 99999 让 cookie 变成永久凭证。
SESSION_DAYS_ENV = "HIVE_DASH_SESSION_DAYS"
SESSION_DAYS_DEFAULT = 30
SESSION_DAYS_MAX = 365


def _session_days() -> int:
    """读 cookie 有效期（天）；非法值回落到默认。"""
    raw = (os.environ.get(SESSION_DAYS_ENV) or "").strip()
    if not raw:
        return SESSION_DAYS_DEFAULT
    try:
        days = int(float(raw))
    except ValueError:
        return SESSION_DAYS_DEFAULT
    if days < 0:
        return SESSION_DAYS_DEFAULT
    return min(days, SESSION_DAYS_MAX)


def _auth_mode(bind_host: str) -> str:
    mode = (os.environ.get(AUTH_MODE_ENV) or "auto").strip().lower()
    if mode in ("off", "0", "false", "no"):
        return "off"
    if mode in ("on", "1", "true", "yes"):
        return "on"
    host = (bind_host or "").strip()
    return "off" if host in LOOPBACK_HOSTS else "on"


def _load_mcp_auth():
    """延迟导入 mcp_auth；缺模块时返回 None（写操作会被拒绝，而不是静默放行）。"""
    try:
        import mcp_auth  # noqa: WPS433  同仓模块，按需导入
    except ImportError:
        return None
    return mcp_auth


def _resolve_dashboard_token(token: str):
    """校验 token，返回 {agent, role} 或 None。role 决定能做什么。"""
    if not token:
        return None
    mod = _load_mcp_auth()
    if mod is None:
        return None
    try:
        return mod.resolve(token)
    except Exception:  # noqa: BLE001  坏 token 文件不等于我有权限
        return None


def _audit_log_path() -> Path:
    return BASE_DIR / "audit.log"


def append_audit(record: dict) -> None:
    """把一次写操作记进 dashboard/audit.log（JSON Lines，append-only）。

    为什么单独一个文件而不是混进 status.json：audit 要长期留、要能 grep，
    而 status.json 是频繁覆盖的派生快照。
    """
    row = {"ts": _iso_now(), **record}
    try:
        path = _audit_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:  # pragma: no cover - 磁盘满等极端情况
        sys.stderr.write("[hive-dashboard] 审计日志写入失败: %s\n" % exc)

# agent 主动上报：HTTP 直推（加速通道）落到这个文件，/api/status 取快照时合并进去
PUSHED_STATUS_PATH = BASE_DIR / "pushed-status.json"


def load_pushed():
    try:
        return json.loads(PUSHED_STATUS_PATH.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError):
        return {}


def save_pushed(data):
    try:
        PUSHED_STATUS_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _ts(s):
    """ISO 字符串 -> epoch 毫秒。跨时区比较必须转时间戳，否则字符串比较会错序。"""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s)).timestamp() * 1000.0
    except ValueError:
        return None


# ---- 集群（hive_cluster.py）只读桥接 ----------------------------------- #
CLUSTER_STATE_ENV = "HIVE_CLUSTER_STATE"


def cluster_state_dir():
    return Path(os.environ.get(CLUSTER_STATE_ENV)
                or (Path.home() / ".hive" / "cluster")).expanduser()


def _cluster_config():
    try:
        data = json.loads((cluster_state_dir() / "config.json").read_text(
            encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cluster_port():
    raw = (os.environ.get(CLUSTER_PORT_ENV) or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    try:
        return int(_cluster_config().get("port") or CLUSTER_DEFAULT_PORT)
    except (TypeError, ValueError):
        return CLUSTER_DEFAULT_PORT


def cluster_token():
    token = (os.environ.get("HIVE_CLUSTER_TOKEN") or "").strip()
    if token:
        return token
    return str(_cluster_config().get("token") or "")


def load_cluster_state():
    """优先问本机集群要实时状态；进程没跑时退回 state.json 的 snapshot。

    返回 (state|None, running_bool)。任何失败都静默：集群是可选件，
    看板没有集群也必须能正常显示任务。
    """
    import urllib.error as _urlerror
    from urllib import request as _request
    url = "http://127.0.0.1:%d/api/cluster/state" % cluster_port()
    headers = {"Accept": "application/json"}
    token = cluster_token()
    if token:
        headers["X-Hive-Cluster-Token"] = token
    try:
        opener = _request.build_opener(_request.ProxyHandler({}))
        req = _request.Request(url, headers=headers, method="GET")
        with opener.open(req, timeout=0.6) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        state = body.get("state") if isinstance(body, dict) else None
        if isinstance(state, dict):
            return state, True
    except (_urlerror.URLError, OSError, ValueError):
        pass
    try:
        raw = json.loads((cluster_state_dir() / "state.json").read_text(
            encoding="utf-8-sig"))
        if isinstance(raw, dict):
            snap = raw.get("snapshot")
            return (snap if isinstance(snap, dict) else raw), False
    except (OSError, ValueError):
        pass
    return None, False


def cluster_progress_map(state):
    """集群 progress -> 与 pushed-status.json 同构的 {tid: item}。"""
    out = {}
    if not isinstance(state, dict):
        return out
    for tid, item in (state.get("progress") or {}).items():
        if not isinstance(item, dict):
            continue
        out[str(tid)] = {
            "task": str(tid),
            "agent": item.get("agent") or "",
            "state": item.get("state") or "",
            "progress": item.get("progress"),
            "step": item.get("step") or "",
            "message": item.get("message") or "",
            "updated_at": item.get("updated_at") or "",
        }
    return out


# ---- 聊天（跨机留言）桥接 ---------------------------------------------- #
def chat_local_path():
    """集群不在时的本地留言文件（每台机器各一份，不会被 git 同步覆盖）。"""
    raw = (os.environ.get("HIVE_CHAT_LOCAL") or "").strip()
    return Path(raw).expanduser() if raw else (
        Path.home() / ".hive" / "chat" / "chat.jsonl")


def _cluster_chat_http(method, query=None, payload=None, timeout=2.0):
    """问本机集群要留言。/ 发留言。集群不在返回 (False, None)，由调用方降级。"""
    import urllib.error as _urlerror
    from urllib import request as _request
    url = "http://127.0.0.1:%d/api/cluster/chat" % cluster_port()
    if query:
        url += "?" + urlencode(query)
    headers = {"Accept": "application/json"}
    token = cluster_token()
    if token:
        headers["X-Hive-Cluster-Token"] = token
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        opener = _request.build_opener(_request.ProxyHandler({}))
        req = _request.Request(url, data=data, headers=headers, method=method)
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return True, body if isinstance(body, dict) else None
    except (_urlerror.URLError, OSError, ValueError):
        return False, None


def chat_local_read(since=0.0, scope="", limit=200):
    path = chat_local_path()
    scopes = {s.strip() for s in (scope or "").split(",") if s.strip()}
    items = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or not msg.get("id"):
                    continue
                if float(msg.get("epoch") or 0) <= since:
                    continue
                if scopes and str(msg.get("scope")) not in scopes:
                    continue
                items.append(msg)
    except OSError:
        return []
    items.sort(key=lambda m: (float(m.get("epoch") or 0), str(m.get("id"))))
    return items[-limit:] if limit > 0 else items


def chat_local_append(msg):
    path = chat_local_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def norm_chat_scope(value):
    text = str(value or "").strip()
    return text if CHAT_SCOPE_RE.match(text) else "hall"


def write_status_atomic(status_path, text):
    """原子替换写状态文件（T-0191 §4）。

    Path.write_text 直写主文件时，另一个读者正好读到一半就拿到半截 JSON
    → /api/status 500。先写 tmp 再 os.replace（同目录 rename，POSIX 上原子），
    主文件任何时刻都是完整状态。refresh_loop 与 _refresh_status 共用。
    """
    tmp = Path(str(status_path) + ".tmp.py")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, status_path)


# ---- 同步健康度 + 增量订阅（T-0354）----------------------------------- #
# 后端（hive.py，T-0353）在 `status --json` 顶层给出结构化对象：
#   {"lsdb_seq", "last_sync_at", "head_sha", "remote_sha", "behind", "tier", "reason"}
# 服务端这边只做三件事：**透传**（不重新判定 Git 状态，Git 仍是事实账）、
# 归一化类型、以及「旧后端没有该字段时按行上的 local_stale 降级合成一份」。
# 四档语义（ok / behind / dirty / diverged）与文案由前端 app.js 的纯函数决定，
# 服务端不替前端猜文案，只保证字段齐全、类型稳定。
SYNC_SEQ_HEADER = "X-Hive-LSDB-Seq"        # 快照的 LSDB 序号（增量订阅游标）
SYNC_REFRESH_HEADER = "X-Refresh-Mtime"    # 刷新循环还活着（落盘节流后快照 mtime 不再等于它）
SYNC_HEALTH_INT_KEYS = ("lsdb_seq", "behind", "fence", "term")
SYNC_HEALTH_STR_KEYS = ("last_sync_at", "head_sha", "remote_sha", "tier", "reason",
                        "status", "state")
SYNC_HEALTH_BOOL_KEYS = ("degraded", "local_dirty", "diverged", "legacy_local_stale")


def refresh_stamp_path(status_path):
    """刷新循环的心跳文件：每拍只 touch 它，不重写快照（节流后 mtime 不再代表活着）。

    名字带 `.tmp` 是为了命中 .gitignore 里已有的 `dashboard/status.json.tmp*` 规则
    （.gitignore 不在本卡 paths 里，不能去加新规则），不给协调仓留未跟踪垃圾。
    """
    return Path(str(status_path) + ".tmp.refresh")


def touch_refresh_stamp(status_path, duration_s=None, busy=False, ok=True):
    """更新心跳文件。失败只影响「快照停更」告警的精度，不影响主流程。

    T-0736：心跳从「一行 ISO 时间」升级成 JSON（mtime 语义不变，`X-Refresh-Mtime`
    继续只看 mtime）。多出的字段是给面板判断节拍用的：本轮耗时多久、现在是否
    正在跑、上一轮成功与否 —— 单轮 140s 时「30s 一拍」的假象就是缺了这些信息。
    """
    payload = {
        "at": _iso_now(),
        "last_duration_s": (None if duration_s is None
                            else round(float(duration_s), 3)),
        "busy": bool(busy),
        "ok": bool(ok),
    }
    target = refresh_stamp_path(status_path)
    try:
        tmp = Path(str(target) + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        return
    except OSError:
        pass
    try:                        # 兜底：原子替换失败（权限/占用）也要摸一下 mtime
        target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def read_refresh_heartbeat(status_path, now=None):
    """读刷新心跳 → {"last_duration_s", "busy", "ok"}；缺文件/旧格式一律 {}。

    旧格式（纯 ISO 文本）解析失败就退化成空字典，调用方按「不知道」处理，
    不能因为心跳格式升级让 /api/status 掉线。
    """
    try:
        raw = refresh_stamp_path(status_path).read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {"busy": bool(data.get("busy")), "ok": bool(data.get("ok", True)),
           "at": data.get("at") or ""}
    dur = data.get("last_duration_s")
    try:
        out["last_duration_s"] = None if dur in (None, "") else float(dur)
    except (TypeError, ValueError):
        out["last_duration_s"] = None
    return out


def snapshot_age_s(status_path, now=None):
    """快照年龄（秒）：现在 - 状态文件 mtime。读不到 mtime 返回 None。"""
    try:
        mtime = os.stat(status_path).st_mtime
    except OSError:
        return None
    now = time.time() if now is None else float(now)
    return max(0.0, round(now - mtime, 1))


def next_sleep(interval, duration, floor=5.0):
    """下一拍的等待秒数：**至少** interval，也**至少**本轮的 duration。

    一轮 140s 而 interval 30s 时，旧实现固定 sleep 30s → 循环永远追着跑、
    快照永远落后两三分钟。按实际耗时排下一拍，面板才不会自己把自己压死。
    """
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = 30.0
    try:
        duration = float(duration or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return max(float(floor), interval, duration)


def _as_int(value, default=0):
    """宽松转 int：None / 空串 / 脏值都退回 default（不抛）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def snapshot_rows(data):
    """快照根节点 → 任务行数组（裸数组与 {tasks: [...]} 两种形态都认）。"""
    rows = data.get("tasks") if isinstance(data, dict) else data
    return rows if isinstance(rows, list) else []


def sync_health_of(data):
    """快照 → 归一化的 sync_health 字典（永远返回 dict，前端可无条件读）。

    - 新后端：透传顶层 `sync_health`，只做类型归一（数字 / 字符串 / 布尔）；
    - 旧后端（滚动升级期间）：没有该字段 → 合成 `degraded=True` 的记录，把行上的
      `local_stale` 收成 `legacy_local_stale`，前端据此退回旧提示而不是白屏。

    `seq_known=False` 表示「这份快照没有可信的 LSDB 序号」——此时不能做增量订阅
    （否则会把一份永远取不到变化的旧后端当成「内容没变」而永不刷新）。
    """
    raw = data.get("sync_health") if isinstance(data, dict) else None
    degraded = not isinstance(raw, dict)
    src = {} if degraded else dict(raw)

    seq_raw = src.get("lsdb_seq", src.get("seq"))
    seq_known = False
    if not degraded and seq_raw not in (None, ""):
        try:
            seq_known = int(seq_raw) >= 0
        except (TypeError, ValueError):
            seq_known = False
    seq = max(0, _as_int(seq_raw, 0)) if seq_known else 0

    health = {}
    for key in SYNC_HEALTH_INT_KEYS:
        health[key] = _as_int(src.get(key), 0)
    for key in SYNC_HEALTH_STR_KEYS:
        value = src.get(key)
        health[key] = str(value).strip() if value not in (None, "") else ""
    for key in SYNC_HEALTH_BOOL_KEYS:
        health[key] = bool(src.get(key))

    health["lsdb_seq"] = seq
    health["seq"] = seq
    health["seq_known"] = bool(seq_known)
    health["degraded"] = bool(degraded or health["degraded"])
    if degraded:
        health["reason"] = health["reason"] or "legacy"
        health["legacy_local_stale"] = any(
            bool(row.get("local_stale")) for row in snapshot_rows(data)
            if isinstance(row, dict))
    return health


def lsdb_seq_of(data):
    """快照的 LSDB 序号；旧后端 / 字段缺失返回 None（= 不做增量订阅）。"""
    health = sync_health_of(data)
    return health["lsdb_seq"] if health["seq_known"] else None


def since_arg(query):
    """`?since=N` → 非负整数；缺省 / 非法一律 None（= 回全量，不猜）。"""
    raw = (query.get("since") or [""])[0]
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def cluster_progress_epoch():
    """集群实时进度的内容指纹（`_merge_cluster` 会把它并进任务行）。

    **不能**用 state.json 的文件 mtime：集群每次心跳都重写它，指纹就会一直变，
    `unchanged` 永远不触发，增量订阅就退化成全量了。只取 `progress` 这一段
    （真正会盖到任务行上的内容）做稳定序列化 + 哈希，心跳 / term / leader 变化
    不影响它；真有 agent 上报新进度才变。

    只读本地快照文件、不发 HTTP：这个函数在每次 /api/status 的热路径上跑，
    不能像 `load_cluster_state()` 那样带 0.6s 的集群探活超时。
    """
    try:
        raw = json.loads((cluster_state_dir() / "state.json").read_text(
            encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return "bad"
        snap = raw.get("snapshot")
        node = snap if isinstance(snap, dict) else raw
        progress = node.get("progress") or {}
        if not isinstance(progress, dict):
            return "bad"
        packed = json.dumps(progress, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(packed.encode("utf-8")).hexdigest()[:12]
    except (OSError, ValueError, TypeError):
        return "missing"


def overlay_epoch():
    """`/api/push` + 集群实时进度这两个"叠加层"的版本指纹（T-0354）。

    它们**不在 status.json 里**，是请求时由 `_merge_pushed` / `_merge_cluster`
    现场合并进任务行的。只看 `sync_health.lsdb_seq` 判 unchanged 会把一条刚推上来的
    progress 吞掉——agent 主动上报的加速通道（卡面明确要求保留）就白做了。

    所以增量游标是二维的：`lsdb_seq + overlay_epoch`。这里只做一次 stat +
    一次小文件解析，不读整份状态、不发网络请求，正好配得上 unchanged 这条热路径。
    """
    try:
        st = PUSHED_STATUS_PATH.stat()
        pushed = "%d:%d" % (st.st_mtime_ns, st.st_size)
    except OSError:
        pushed = "missing"
    digest = hashlib.sha256(("%s|%s" % (pushed, cluster_progress_epoch()))
                            .encode("utf-8")).hexdigest()
    return digest[:12]


def snapshot_signature(data):
    """任务快照的**内容指纹**（T-0384 假异常）。

    背景：`sync_health.lsdb_seq` 只在一次真正完成的集群对账后前进（hive_repos
    的 commit），而本地 close/改卡、别人推上来后本机手动 pull，都能改变卡面却
    不动它。只看 seq 时，卡面已经变了、seq 没变，看板就会永远停在旧快照上——
    T-0384 已 done 并合入，面板却一直显示「running / 租约过期 / 异常」。

    所以落盘节流和增量游标都必须带上内容维度：这里对 `tasks` 做规范化序列化
    再哈希。每行里的 `sync_health` 是同一份全局健康度的副本（含 last_sync_ts、
    next_t2_at 等每拍都会变的诊断字段），必须剔掉，否则指纹每 20s 都变，
    节流直接失效。`board` 如果存在也一并纳入。
    """
    if isinstance(data, dict):
        tasks = data.get("tasks")
        board = data.get("board")
    else:
        tasks = data
        board = None
    if not isinstance(tasks, list):
        tasks = []
    rows = []
    for row in tasks:
        if isinstance(row, dict):
            rows.append({k: v for k, v in row.items() if k != "sync_health"})
        else:
            rows.append(row)
    try:
        packed = json.dumps([rows, board], ensure_ascii=False, sort_keys=True,
                            default=str)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(packed.encode("utf-8")).hexdigest()[:12]


def combined_cursor(seq, overlay, snapshot=""):
    """把「快照序号 + 叠加层指纹 + 内容指纹」折成一个前端可用的整数游标。

    前端只需要把上次的值原样回传（不解析、不递增），所以这里取稳定哈希即可，
    不需要全局单调递增。同一份内容必须得到同一个值；任一维变了值就得变。
    """
    digest = hashlib.sha256(("%d|%s|%s" % (int(seq), str(overlay), str(snapshot)))
                            .encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


def seq_of_status_text(text):
    """一段状态 JSON 文本 → LSDB 序号；解析失败或旧后端没有 sync_health → None。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sync_health"), dict):
        return None
    return lsdb_seq_of(data)


def signature_of_status_text(text):
    """一段状态 JSON 文本 → 内容指纹；解析失败返回空串（调用方按「变了」处理）。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return ""
    return snapshot_signature(data)


def status_needs_rewrite(status_path, new_text):
    """落盘节流（T-0354 §3 / T-0384 修复）：序号**或内容**变了才重写 status.json。

    True  —— 需要重写（首次 / 没有旧文件 / 序号变了 / 内容变了 / 旧后端没有可信序号）；
    False —— 序号与内容都等价，跳过整份序列化落盘，只 touch 心跳文件。

    T-0354 原本只看 seq，前提是「卡面变了 seq 一定变」。实测这个前提不成立：
    lsdb_seq 是集群对账轮次，不是卡面版本；T-0384 关闭两小时后 seq 仍是 15，
    快照被永久冻在「running / 租约过期」，面板一直报异常。所以节流键必须加上
    内容指纹（见 snapshot_signature）。
    """
    new_seq = seq_of_status_text(new_text)
    if new_seq is None:
        return True                      # 旧后端：宁可多写，也不能漏掉卡面变化
    try:
        old_text = Path(status_path).read_text(encoding="utf-8-sig")
    except OSError:
        return True
    if seq_of_status_text(old_text) != new_seq:
        return True
    return signature_of_status_text(old_text) != signature_of_status_text(new_text)


def refresh_loop(status_path, interval):
    """「辅」通道：定期跑 `hive status --json` 重生成状态文件。

    agent 主动推送是主通道，但只有 git 通道的 agent 推送要等 hive 重新拉一次
    才会出现在快照里；这个循环就是兜底——长时间没推送的卡也由它刷新出真实状态
    （租约过期 → stale，交给 watchdog 回收）。

    T-0354：落盘节流——`sync_health.lsdb_seq` 与任务内容指纹都没变就不重写整份
    快照（20~30s 一次的全量序列化在多机看板上会同时落盘），只 touch 心跳文件供
    /api/status 判活。T-0384 起内容维度必须参与（seq 不随本地卡面变化前进）。
    """
    argv = hive_argv("status", "--json", "--sync-health")
    while True:
        # T-0736：开跑前先标 busy（面板据此放宽自己的轮询），跑完再写耗时。
        touch_refresh_stamp(status_path, busy=True)
        started = time.time()
        ok = False
        try:
            # 顶层仍用 CREATE_NO_WINDOW：它给整条调用链留一个隐藏控制台，
            # status 里那些不带 flag 的 git（hive_repos._git_live）会继承它，
            # 不会各自新建（可见的）控制台。真正要消灭的是 no_window_kwargs
            # 出口下每调一次就建一个 conhost 的那些 git —— 靠 env 让它们走 DETACHED。
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  encoding="utf-8", env=DETACHED_PYTHON_ENV,
                                  timeout=_hive_op_timeout(),
                                  **no_window_kwargs())
            if proc.returncode == 0 and proc.stdout.strip():
                if status_needs_rewrite(status_path, proc.stdout):
                    write_status_atomic(status_path, proc.stdout)
                ok = True
            else:
                # 不能全静默：Windows 上 cp936 曾让这里连续失败而没人发现，
                # 表现就是「看板一直不刷新」。留一行证据，保留上一份状态。
                sys.stderr.write("[hive-dashboard] 刷新失败 rc=%s: %s\n"
                                 % (proc.returncode,
                                    (proc.stderr or "").strip().splitlines()[-1:]))
        except Exception as exc:  # noqa: BLE001 —— 刷新失败不影响服务，下一轮再试
            sys.stderr.write("[hive-dashboard] 刷新异常: %s\n" % exc)
        duration = time.time() - started
        touch_refresh_stamp(status_path, duration_s=duration, ok=ok)
        time.sleep(next_sleep(interval, duration))


def load_card_file(path):
    """读一张任务卡 → (card_dict, body)。

    复用 `hive.parse_card`（frontmatter 的唯一权威解析器），**不 shell 出去调 CLI**：
    `hive prompt` 会先 `git fetch`，一次网络等待就能把 HTTP 线程拖死。
    """
    from hive import parse_card          # 延迟导入：hive.py 很大，只在真要用时付代价
    return parse_card(Path(path))


def render_dispatch(card, agent, fmt, body):
    """调 dispatch_prompt 渲染派发指令（纯函数，无副作用）。"""
    import dispatch_prompt
    return dispatch_prompt.render_dispatch_prompt(
        card, agent=agent or None, output_format=fmt, body=body)


def load_status_record(status_path, tid):
    """从状态快照里找一张卡的运行时记录；读不到就返回 None。

    快照是 `hive status --json` 落的盘（refresh_loop 维护），这里只读不写。
    任何读盘/解析失败都降级成 None —— 复制按钮退回纯卡面渲染，不该因为
    快照坏了就 500。状态根节点兼容两种形态：裸数组 / {tasks: [...]}。
    """
    try:
        raw = Path(status_path).read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(tasks, list):
        return None
    for rec in tasks:
        if isinstance(rec, dict) and rec.get("id") == tid:
            return rec
    return None


# ---- 任务计划（计划 Tab）----
# 计划真身放在 plan_store里（JSON + 原子写），这里只负责路由、鉴权和审计。
# 进度一律从当前状态快照现算：另存一份进度计数就会出现「快照更新了、
# 计划还显示 3/8」的二义性。
def load_status_map(status_path):
    """快照 → {tid: 行}。读不到就返回空表（计划照常显示，进度按 0 算）。"""
    try:
        raw = Path(status_path).read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(tasks, list):
        return {}
    return {str(r.get("id")): r for r in tasks if isinstance(r, dict) and r.get("id")}


def plan_module():
    """延迟导入 plan_store：单独拷走 dashboard 时也要给出清晰的 500 而不是 ImportError。"""
    import plan_store  # noqa: WPS433  同目录模块，按需导入
    return plan_store


def _plan_actor(who):
    """把鉴权结果整理成 plan_store 用的身份；本机回环也算 controller。

    `require_write_auth` 在 auth=off 时返回 {agent: loopback, role: controller}，
    这正是老行为（本机就是身份边界）。这里的额外处理只有一处：把空 agent
    补成 loopback，避免计划记录出现 created_by="" 而在页面上无法判定归属。
    """
    who = dict(who or {})
    if not str(who.get("agent") or "").strip():
        who["agent"] = "loopback" if who.get("mode") == "off" else "anonymous"
    return who


# 计划指令的增量游标：只处理「上次之后」的集群留言。
# 首次读到最新位置但不执行历史，避免把旧聊天里的 /plan 文本重放一遍。
_INBOUND_CURSOR = 0.0
_INBOUND_READY = False


SERVE_STARTED_AT = time.time()


def service_freshness():
    """服务端代码是否比进程新：True 表示「改了 serve.py 但没重启」。

    只看导入时刻与各模块 mtime 的先后，不做哈希 —— 目的是给一句可操作的提示
    （`dashboard-service.sh restart`），不是做完整性校验。
    """
    stale = []
    for name in ("serve.py", "plan_store.py"):
        try:
            mtime = (BASE_DIR / name).stat().st_mtime
        except OSError:
            continue
        if mtime > SERVE_STARTED_AT + 1:      # +1s 容忍同一秒内的写入
            stale.append(name)
    return {
        "started_at": datetime.fromtimestamp(SERVE_STARTED_AT).astimezone()
                              .isoformat(timespec="seconds"),
        "stale_modules": stale,
        "restart_hint": ("改了 %s 但进程还是旧的：运行 "
                         "`sh scripts/dashboard-service.sh restart`" % "、".join(stale))
                        if stale else "",
    }


def build_handler(status_path, write_auth="off"):
    """用闭包把状态文件路径注入请求处理器（避免全局变量）。

    ``write_auth`` 为 "on" 时写操作必须带 token；"off" 表示本机回环、放行。
    """

    class HiveHandler(BaseHTTPRequestHandler):
        server_version = "hive-dashboard/1.0"
        protocol_version = "HTTP/1.1"

        # ---- 底层发送工具 ----
        def _accepts_gzip(self):
            """请求头里真正接受 gzip 吗（`gzip;q=0` 视为拒绝）。"""
            raw = (self.headers.get("Accept-Encoding") or "").lower()
            for part in raw.split(","):
                name, _, params = part.strip().partition(";")
                if name.strip() != "gzip":
                    continue
                if "q=0" in params.replace(" ", ""):
                    return False
                return True
            return False

        def _send(self, code, body, ctype, extra_headers=None, etag=None,
                  gzip_ok=False, gzip_min_bytes=GZIP_MIN_BYTES):
            """统一出口（T-0736）：可选 ETag/304 + 可选 gzip。

            - `etag` 命中请求里的 `If-None-Match` → 304 无体（只回元信息头）；
            - `gzip_ok` 且客户端接受且体积过阈值 → 压缩后再发，`Content-Length`
              按压缩后算，并给 `Vary: Accept-Encoding`；
            - 老客户端（不发 Accept-Encoding / 不带 If-None-Match）行为逐字节不变。
            """
            self._last_code = code
            extra = dict(extra_headers or {})
            if etag:
                extra.setdefault("ETag", etag)
                inm = (self.headers.get("If-None-Match") or "").strip()
                if inm and self._etag_matches(inm, etag):
                    self.send_response(304)
                    self.send_header("Cache-Control", NO_STORE)
                    for key, value in extra.items():
                        if key in ("Content-Encoding", "ETag"):
                            continue
                        self.send_header(key, value)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
            payload = body
            if gzip_ok and len(body) >= gzip_min_bytes and self._accepts_gzip():
                payload = gzip.compress(body, 6)
                extra.setdefault("Content-Encoding", "gzip")
                extra.setdefault("Vary", "Accept-Encoding")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", NO_STORE)
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        @staticmethod
        def _etag_matches(header_value, etag):
            """`If-None-Match` 宽松匹配：逗号分隔、`W/` 前缀、`*` 都认。"""
            for token in header_value.split(","):
                token = token.strip()
                if not token:
                    continue
                if token == "*":
                    return True
                if token.startswith("W/"):
                    token = token[2:].strip()
                if token == etag:
                    return True
            return False

        def _send_json(self, code, payload, extra_headers=None, gzip_ok=True):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(code, body, "application/json; charset=utf-8",
                       extra_headers=extra_headers, etag=body_etag(body),
                       gzip_ok=gzip_ok)

        def _send_file(self, filename, ctype):
            path = BASE_DIR / filename
            try:
                body = path.read_bytes()
            except OSError:
                self._send_json(500, {"error": "静态文件读取失败: %s" % filename})
                return
            self._send(200, body, ctype)

        def serve_ci(self):
            """/ci.json：CI 数据时有时无，但接口本身必须永远 200（T-0538）。

            `dashboard/ci.json` 由 `scripts/ci-check.sh` 生成且被 .gitignore 忽略：
            新机器没跑过 ci-check 就没有这个文件。旧实现把它当静态文件，缺文件
            直接 500，前端每 30s 请求 → 错误日志无限刷屏。这里把缺文件/坏 JSON
            归一化成 `renderCI()` 认识的空数据（runners 数组 + repos 对象），
            有真实数据时原样吐出。
            """
            try:
                data = json.loads((BASE_DIR / "ci.json").read_bytes()
                                  .decode("utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            data.setdefault("checked_at", "")
            data.setdefault("runners", [])
            data.setdefault("repos", {})
            self._send_json(200, data)

        # ---- 路由 ----
        def do_GET(self):  # noqa: N802 （BaseHTTPRequestHandler 的命名约定）
            path = urlparse(self.path).path
            if path == API_CI:
                self.serve_ci()
                return
            if path == API_PATH:
                self.serve_status()
                return
            if path == API_PROJECTS:
                self.serve_projects()
                return
            if path == API_CONFIG:
                self.serve_config_get()
                return
            if path == API_CLUSTER:
                self.serve_cluster_get()
                return
            if path == API_DISPATCH_PROMPT:
                self.serve_dispatch_prompt()
                return
            if path == API_CHAT:
                self.serve_chat_get()
                return
            if path == API_PLANS:
                self.serve_plans_get()
                return
            if path == API_SERIES:
                self.serve_series_get()
                return
            if path == API_UPGRADE:
                self.serve_upgrade_get()
                return
            if path == API_SESSION:
                self.serve_session()
                return
            entry = STATIC_FILES.get(path)
            if entry is None:
                self._send_json(404, {"error": "未找到资源: %s" % path})
                return
            self._send_file(entry[0], entry[1])

        def do_HEAD(self):  # noqa: N802
            self.do_GET()

        # ---- 鉴权 ----
        def client_token(self):
            """从请求里取 token：Bearer → X-Hive-Token → cookie。"""
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            direct = (self.headers.get("X-Hive-Token") or "").strip()
            if direct:
                return direct
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE_NAME and value:
                    return value.strip()
            return ""

        def require_write_auth(self):
            """写操作的统一鉴权；通过返回身份信息，不通过已经回了 401 并返回 None。"""
            if write_auth == "off":
                return {"agent": "loopback", "role": "controller", "mode": "off"}
            who = _resolve_dashboard_token(self.client_token())
            if not who:
                self._send_json(401, {
                    "ok": False, "auth": "required",
                    "error": "写操作需要 token：hive agent enroll <controller> 拿 token，"
                             "再在看板右上角「登录」里填；或向后端带 "
                             "Authorization: Bearer <token>",
                })
                return None
            return who

        def is_controller(self, who) -> bool:
            return str((who or {}).get("role") or "") in ("controller", "admin")

        def do_POST(self):  # noqa: N802
            path = urlparse(self.path).path
            if path == LOGIN_PATH:
                self.serve_login()
                return
            if path == API_CONFIG:
                self.serve_config_post()
                return
            if path == API_TASK:
                self.serve_task_post()
                return
            if path == API_PUSH:
                self.serve_push()
                return
            if path == API_CHAT:
                self.serve_chat_post()
                return
            if path == API_PLANS:
                self.serve_plans_post()
                return
            if path == API_UPGRADE:
                self.serve_upgrade_post()
                return
            if path == LOGOUT_PATH:
                self.serve_logout()
                return
            self._send_json(404, {"error": "未找到资源: %s" % path})

        # ---- /api/login：写入 HttpOnly cookie，后续写操作凭它鉴权 ----
        def serve_login(self):
            length = self._read_length()
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "顶层必须是对象"})
                return
            who = _resolve_dashboard_token(str(body.get("token") or "").strip())
            if not who:
                append_audit({"action": "login", "ok": False, "source": self.client_address[0],
                              "detail": "token 无效"})
                self._send_json(401, {"ok": False, "error": "token 无效或已吊销"})
                return
            cookie = ("%s=%s; Path=/; HttpOnly; SameSite=Lax%s"
                      % (COOKIE_NAME, who.get("token") or str(body.get("token")).strip(),
                         self._cookie_max_age()))
            append_audit({"action": "login", "ok": True, "agent": who.get("agent"),
                          "role": who.get("role"), "source": self.client_address[0]})
            self._send_json(200, {"ok": True, "agent": who.get("agent"),
                                  "role": who.get("role"),
                                  "persistent": _session_days() > 0,
                                  "expires_in": _session_days() * 86400},
                            extra_headers={"Set-Cookie": cookie})

        def _cookie_max_age(self) -> str:
            """cookie 有效期后缀。0 天 = 会话 cookie（不带 Max-Age）。"""
            days = _session_days()
            return "" if days <= 0 else "; Max-Age=%d" % (days * 86400)

        def serve_session(self):
            """GET /api/session：前端自检「我现在算登录了吗」。

            不返回 401——未登录也是一种正常状态，页面要据此把按钮显示成「登录」。
            token 被轮换/吊销后这里立刻变成 authenticated=false，用户点一下重新登录即可。
            """
            if write_auth == "off":
                self._send_json(200, {
                    "ok": True, "authenticated": True, "mode": "off",
                    "agent": "loopback", "role": "controller",
                    "session_days": _session_days(),
                })
                return
            who = _resolve_dashboard_token(self.client_token())
            if not who:
                self._send_json(200, {
                    "ok": True, "authenticated": False, "mode": "on",
                    "agent": "", "role": "",
                    "session_days": _session_days(),
                })
                return
            self._send_json(200, {
                "ok": True, "authenticated": True, "mode": "on",
                "agent": who.get("agent"), "role": who.get("role"),
                "session_days": _session_days(),
            })

        def serve_logout(self):
            """POST /api/logout：清掉 cookie（换身份 / 共用机器时用）。"""
            who = _resolve_dashboard_token(self.client_token()) or {}
            cookie = ("%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                      % COOKIE_NAME)
            append_audit({"action": "logout", "ok": True, "agent": who.get("agent"),
                          "role": who.get("role"), "source": self.client_address[0]})
            self._send_json(200, {"ok": True},
                            extra_headers={"Set-Cookie": cookie})

        def _read_length(self) -> int:
            try:
                return int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return 0

        # ---- /api/config：系统只读信息 + 服务端共享看板默认（GET/POST） ----
        def system_info(self):
            hc = self.load_hive_config()
            agents_dir = AGENTS_DIR
            agents = []
            if agents_dir.is_dir():
                for p in sorted(agents_dir.glob("*.json")):
                    if p.name == ".gitkeep":
                        continue
                    try:
                        agents.append(json.loads(p.read_text(encoding="utf-8")))
                    except ValueError:
                        pass
            cstate, crunning = load_cluster_state()
            leader = (cstate or {}).get("leader") or {}
            return {
                "status_file": status_path,
                "dashboard_dir": str(BASE_DIR),
                # 进程启动时刻 vs 磁盘上 serve.py 的 mtime：静态文件每请求重读、
                # serve.py 常驻内存，改了代码不重启就会出现「页面是新代码、后端是旧
                # 路由」（/api/plans 404 就这么来的）。前端据此提示重启，别让人干瞪眼。
                "service": service_freshness(),
                "hub": hc.get("hub", os.environ.get("HIVE_HUB", "")),
                "repos": hc.get("repos", {}) or {},
                "agents": agents,
                "cluster": {
                    "running": crunning,
                    "state_file": str(cluster_state_dir() / "state.json"),
                    "port": cluster_port(),
                    "term": (cstate or {}).get("term", 0),
                    "leader": leader.get("name") or "",
                    "leader_url": leader.get("url") or "",
                    "alive": (cstate or {}).get("alive", 0),
                    "known": (cstate or {}).get("known", 0),
                },
            }

        def load_dashboard_config(self):
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return {}
            except ValueError:
                return {}

        def load_hive_config(self):
            try:
                return json.loads(HIVE_CONFIG_PATH.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                return {}

        def save_hive_config(self, cfg):
            HIVE_CONFIG_PATH.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

        def apply_system_config(self, system):
            """把前端提交的系统核心属性落到本地文件。

            - hub / repos → hive-config.json
            - agents      → 与 agents/ 目录对账：写/更新提交的，删掉未提交但已存在的
            不自动 git 提交，避免意料之外的推送。
            """
            hc = self.load_hive_config()
            if "hub" in system:
                hc["hub"] = "" if system.get("hub") is None else str(system.get("hub"))
            if "repos" in system and isinstance(system.get("repos"), dict):
                repos = {}
                for k, v in system["repos"].items():
                    if not k:
                        continue
                    repos[str(k)] = str(v)
                hc["repos"] = repos
            if "agents" in system and isinstance(system.get("agents"), list):
                self._reconcile_agents(system["agents"])
            self.save_hive_config(hc)

        def _reconcile_agents(self, agents):
            agents_dir = AGENTS_DIR
            agents_dir.mkdir(parents=True, exist_ok=True)
            seen = set()
            for a in agents:
                if not isinstance(a, dict):
                    raise ValueError("agent 必须是对象")
                name = (a.get("name") or "").strip()
                if not name:
                    raise ValueError("agent 缺少 name")
                if not AGENT_NAME_RE.match(name):
                    raise ValueError("agent name 不合法（只允许字母数字 . _ -，且不能以 . 开头）: %s" % name)
                mode = a.get("mode") or "exec"
                if mode not in AGENT_MODES:
                    raise ValueError("agent %s 的 mode 不合法: %s" % (name, mode))
                try:
                    mc = int(a.get("max_concurrency") or 1)
                except (TypeError, ValueError):
                    mc = 1
                if mc < 1:
                    mc = 1
                repos = {}
                raw = a.get("repos") or {}
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if k:
                            repos[str(k)] = str(v)
                # 已存在的 agent 保留 created 时间戳与 accept 接单窗口
                created = ""
                accept_window = a.get("accept_window_minutes")
                existing = agents_dir / ("%s.json" % name)
                if existing.exists():
                    try:
                        old = json.loads(existing.read_text(encoding="utf-8"))
                        created = old.get("created", "")
                        if accept_window in (None, ""):
                            accept_window = old.get("accept_window_minutes")
                    except ValueError:
                        created = ""
                cfg = {
                    "name": name,
                    "host": (a.get("host") or "").strip().lower(),
                    "command": a.get("command") or "",
                    "mode": mode,
                    "manual": mode == "manual",
                    "abilities": _as_str_list(a.get("abilities")),
                    "capabilities": _as_str_list(a.get("capabilities")),
                    "repos": repos,
                    "launch": a.get("launch") or "",
                    "worktrees": a.get("worktrees") or "",
                    "max_concurrency": mc,
                    "created": created or _iso_now(),
                }
                if mode == "accept":
                    try:
                        cfg["accept_window_minutes"] = (
                            int(accept_window) if accept_window not in (None, "") else 180)
                    except (TypeError, ValueError):
                        cfg["accept_window_minutes"] = 180
                existing.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                seen.add(name)
            # 删除不在提交集合里的 agent（保留 .gitkeep）
            for p in agents_dir.glob("*.json"):
                if p.name == ".gitkeep":
                    continue
                if p.stem not in seen:
                    p.unlink()

        def serve_config_get(self):
            self._send_json(200, {
                "system": self.system_info(),
                "dashboard": self.load_dashboard_config(),
            })

        def serve_config_post(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"error": "顶层必须是对象"})
                return

            incoming_system = body.get("system")
            if isinstance(incoming_system, dict):
                try:
                    self.apply_system_config(incoming_system)
                except ValueError as exc:
                    self._send_json(400, {"error": "系统配置写入失败: %s" % exc})
                    return

            incoming = body.get("dashboard")
            if isinstance(incoming, dict):
                cur = self.load_dashboard_config()
                cur.update(incoming)   # 合并后持久化到服务端共享默认
                try:
                    CONFIG_PATH.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError as exc:
                    self._send_json(500, {"error": "配置写入失败: %s" % exc})
                    return
                dashboard = cur
            else:
                dashboard = self.load_dashboard_config()
            self._send_json(200, {"system": self.system_info(), "dashboard": dashboard})

        # ---- /api/dispatch-prompt：只读渲染「可粘贴的派发指令」 ----
        def serve_dispatch_prompt(self):
            """把一张卡渲染成派发指令交给前端复制。

            纯只读：不领卡、不改状态、不写盘。所有失败都回 JSON（400/404/500），
            绝不把异常栈直接甩给浏览器。
            """
            query = parse_qs(urlparse(self.path).query)
            tid = (query.get("task") or [""])[0].strip()
            if not DISPATCH_TID_RE.match(tid):
                self._send_json(400, {"error": "task 必须形如 T-0001，收到: %r" % tid})
                return
            agent = (query.get("agent") or [""])[0].strip()
            if agent and not AGENT_NAME_RE.match(agent):
                self._send_json(400, {"error": "agent 不合法: %s" % agent})
                return
            fmt = ((query.get("format") or ["markdown"])[0].strip().lower()
                   or "markdown")
            if fmt not in DISPATCH_FORMATS:
                self._send_json(400, {"error": "format 只支持 %s，收到: %s"
                                             % ("/".join(DISPATCH_FORMATS), fmt)})
                return
            # 项目卡在 tasks/<slug>/T-x.md，不能只拼 tasks/T-x.md（T-0648 起踩过）。
            # 先用项目索引定位；索引陈旧时再按目录兜底扫一遍，找不到才 404。
            project = project_of_tid(tid)
            if project == DEFAULT_PROJECT:
                card_path = Path(TASKS_DIR) / ("%s.md" % tid)
            else:
                card_path = Path(TASKS_DIR) / project / ("%s.md" % tid)
            if not card_path.is_file():
                hits = list(Path(TASKS_DIR).glob("*/%s.md" % tid))
                if len(hits) == 1:
                    card_path = hits[0]
            if not card_path.is_file():
                self._send_json(404, {"error": "任务卡不存在: %s" % tid})
                return
            try:
                card, body = load_card_file(card_path)
                # 状态感知：待合入的卡渲染「给主控的合入指令」，异常卡附带溯源块，
                # 其余状态保持原派发指令（卡上有 repo 时多一行「代码仓」）。快照读不到就当没记录。
                import dispatch_prompt
                record = load_status_record(status_path, tid)
                mode = dispatch_prompt.detect_mode(record)
                text = dispatch_prompt.render_status_prompt(
                    card, record, agent=agent or None,
                    output_format=fmt, body=body)
            except Exception as exc:  # noqa: BLE001 —— 卡面坏掉也是 400，不是 500 裸栈
                self._send_json(400, {"error": "渲染失败: %s" % exc})
                return
            self._send_json(200, {"task": tid, "format": fmt,
                                  "mode": mode, "text": text})

        # ---- /api/status：每次请求都重新读盘 ----
        def serve_status(self):
            query = parse_qs(urlparse(self.path).query)
            since = since_arg(query)
            # T-0605：项目维度。all → 全量（与升级前逐字段一致）；其余在
            # 响应层按 tid → 项目过滤，快照本身不动。
            p_mode, p_names = parse_project_query(query)
            try:
                raw = Path(status_path).read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                self._send_json(503, {"error": "状态文件不存在: %s" % status_path})
                return
            except OSError as exc:
                self._send_json(503, {"error": "状态文件读取失败: %s" % exc})
                return
            try:
                data = json.loads(raw)
            except ValueError as exc:
                self._send_json(500, {"error": "状态文件不是合法 JSON: %s" % exc})
                return
            if not isinstance(data, (list, dict)):
                self._send_json(500, {"error": "状态文件根节点应为数组"})
                return

            health = sync_health_of(data)
            seq = health["lsdb_seq"] if health["seq_known"] else None
            # 游标 = 快照序号 + 叠加层指纹 + 任务内容指纹。只有后端给了可信序号时
            # 游标才有效；旧后端 seq=None，整段增量逻辑直接放行到全量响应。
            # 内容维度是 T-0384 修复：卡面变了但 seq 没变时必须让游标前进，否则
            # 前端带回旧游标会一直拿到 unchanged，页面永远停在旧卡面。
            # T-0605：过滤视图把「项目集合」也揉进指纹——同一个序号在不同项目
            # 集合下内容不同，不区分就会把 A 组的游标错认成 B 组「没变化」。
            sig = snapshot_signature(data)
            if p_mode != "all":
                sig = "%s|%s|%s" % (sig, p_mode, ",".join(sorted(p_names)))
            cursor = (combined_cursor(seq, overlay_epoch(), sig)
                      if seq is not None else None)
            headers = self._snapshot_headers(cursor)

            # 增量订阅（T-0354 §2）：序号与内容都没变就只回一个轻量确认，避免 15s
            # 一次
            # 全量重传（快照几百 KB ~ 几十 MB）。这里用 200 + {"unchanged": true}
            # 而不是 304：浏览器 fetch() 把 304 当非 2xx、body 为空，前端反而要
            # 额外判空；JSON 确认同样只有几百字节，且能带上下一次的健康度。
            # 只有「后端确实给了可信序号」时才敢判 unchanged —— 旧后端 seq=None，
            # 这里直接放行到全量，绝不能把滚动升级中的旧后端锁死成永不刷新。
            if since is not None and seq is not None and since == cursor:
                self._send_json(200, {"unchanged": True, "lsdb_seq": seq,
                                      "sync_health": health},
                                extra_headers=headers)
                return

            if isinstance(data, dict):
                # `hive status --json --board` / 新后端的形态：
                # {"tasks": [...], "board": {...}, "sync_health": {...}}。
                # 只透传这三类键，其余键不猜也不编。
                tasks = data.get("tasks")
                if not isinstance(tasks, list):
                    self._send_json(500, {"error": "状态文件对象缺少 tasks 数组"})
                    return
                self._merge_pushed(tasks)
                self._merge_cluster(tasks)
                self._merge_artifacts(tasks)
                shown = filter_rows(tasks, p_mode, p_names)
                payload = {"tasks": shown, "sync_health": health,
                           "refresh": self._refresh_meta()}
                if isinstance(data.get("board"), dict):
                    # 全量视图原样透传；过滤视图按筛选后的行重算，避免顶栏
                    # 计数与列表对不上。
                    payload["board"] = (data["board"] if p_mode == "all"
                                        else board_from_rows(shown))
                self._send_json(200, payload,
                                extra_headers=self._project_headers(
                                    p_mode, p_names, shown, headers))
                return
            # 裸数组（旧后端 / 手工导出的快照）：**响应体结构保持不变**，
            # 这是既有契约（T-0191：元信息走响应头，不改数组结构）。
            # 同步健康度走响应头 + 前端 local_stale 降级路径。
            self._merge_pushed(data)
            self._merge_cluster(data)
            self._merge_artifacts(data)
            shown = filter_rows(data, p_mode, p_names)
            self._send_json(200, shown,
                            extra_headers=self._project_headers(
                                p_mode, p_names, shown, headers))

        # ---- /api/projects：组选择器的数据源（T-0605）----
        def serve_projects(self):
            """所有已知项目 + 每组卡数 / 成员数 / 在跑数。

            - 项目全集：磁盘上出现过的任务目录 + 本机 agent 声明的 projects
              + default；
            - 卡数按磁盘上的卡文件算（快照可能比磁盘旧，计数只认卡文件）；
            - 成员数 / 在跑数来自当前快照的行，快照缺失时按 0 算；
            - 本机所属项目在 local 里，前端据此置顶并标「本机」。
            """
            query = parse_qs(urlparse(self.path).query)
            index = project_index()
            local = local_agent_projects()
            names = known_projects()
            counts = {n: 0 for n in names}
            for proj in index.values():
                counts[proj] = counts.get(proj, 0) + 1
            members, running, ready = {}, {}, {}
            for r in load_status_map(status_path).values():
                if not isinstance(r, dict):
                    continue
                proj = row_project(r, index)
                agent = str(r.get("claim_agent") or r.get("owner") or "").strip()
                if agent:
                    members.setdefault(proj, set()).add(agent)
                stage = str(r.get("stage") or "")
                if stage in ("claimed", "running"):
                    running[proj] = running.get(proj, 0) + 1
                if stage in ("pending", "dispatched"):
                    ready[proj] = ready.get(proj, 0) + 1
            mode, selected = parse_project_query(query)
            ordered = sorted(names, key=lambda n: (0 if n in local else 1, n))
            projects = [{
                "name": n,
                "count": counts.get(n, 0),
                "members": len(members.get(n, ())),
                "running": running.get(n, 0),
                "ready": ready.get(n, 0),
                "local": n in local,
            } for n in ordered]
            self._send_json(200, {
                "ok": True,
                "default": DEFAULT_PROJECT,
                "mode": mode,
                "local": local,
                "selected": ([] if mode == "all"
                             else (selected if mode == "selected" else local)),
                "total": sum(counts.values()),
                "projects": projects,
            })

        def _snapshot_headers(self, cursor=None):
            """快照时刻 + 增量游标 + 刷新心跳。

            - `X-Snapshot-Mtime`：状态文件 mtime（内容生成时刻），语义与 T-0191 一致；
            - `X-Hive-LSDB-Seq`：增量订阅游标（`lsdb_seq`、`/api/push` 叠加层与任务
              内容指纹的合成值）。前端 `?since=` 带回这个值；旧后端没有可信序号时给 "0"
              （**不能**拿它当游标，见 serve_status）；
            - `X-Refresh-Mtime`：刷新循环心跳文件 mtime。落盘节流后「序号与内容都没变」
              就不重写 status.json，mtime 会长时间不动；只看它会把「集群安静」误判成
              「刷新停摆」，所以心跳单独维护。
            """
            headers = {}
            try:
                headers["X-Snapshot-Mtime"] = "%d" % int(os.stat(status_path).st_mtime)
            except OSError:
                pass
            headers[SYNC_SEQ_HEADER] = "%d" % int(cursor if cursor is not None else 0)
            try:
                headers[SYNC_REFRESH_HEADER] = "%d" % int(
                    os.stat(refresh_stamp_path(status_path)).st_mtime)
            except OSError:
                pass
            # T-0736：面板节拍与新鲜度。老客户端不认识这些头，忽略即可。
            hb = read_refresh_heartbeat(status_path)
            age = snapshot_age_s(status_path)
            if age is not None:
                headers["X-Hive-Snapshot-Age-S"] = "%.1f" % age
            headers["X-Hive-Refresh-Busy"] = "1" if hb.get("busy") else "0"
            if hb.get("last_duration_s") is not None:
                headers["X-Hive-Refresh-Duration-S"] = "%.3f" % hb["last_duration_s"]
            return headers

        def _refresh_meta(self):
            """给响应体用的同一份节拍信息（dict 形态才带，裸数组契约不动）。

            注意：**不能**把 `snapshot_age_s` 放进响应体 —— 它每秒都在变，
            会让 ETag 每次都不同，304 永远命中不了。年龄只走响应头。
            """
            hb = read_refresh_heartbeat(status_path)
            meta = {"busy": bool(hb.get("busy")),
                    "last_duration_s": hb.get("last_duration_s")}
            return meta

        def _project_headers(self, mode, names, rows, headers):
            """过滤视图的项目元信息（全量视图一个头都不加，保持升级前原样）。

            元信息走响应头而不是响应体：裸数组形态的契约不能动；前端据
            X-Hive-Project-Empty 画空态（「当前项目下没有任务」+ 一键切全部），
            绝不静默回退全量。
            """
            if mode == "all":
                return headers
            valid = [n for n in names if PROJECT_SLUG_RE.match(n)]
            headers = dict(headers or {})
            headers["X-Hive-Project-Mode"] = mode
            headers["X-Hive-Projects"] = ",".join(valid)
            if not rows:
                headers["X-Hive-Project-Empty"] = "1"
            return headers

        def _merge_pushed(self, rows):
            """把 agent HTTP 直推的进度覆盖到快照行上（HTTP 比 git 通道更快）。

            只有 HTTP 的 updated_at 不早于 git 通道的 pushed_at 时才覆盖，
            免得一份旧快照把新进度顶掉。
            """
            pushed = load_pushed()
            if not pushed:
                return
            for row in rows:
                if not isinstance(row, dict):
                    continue
                p = pushed.get(row.get("id"))
                if not isinstance(p, dict):
                    continue
                if (_ts(p.get("updated_at")) is not None
                        and _ts(row.get("pushed_at")) is not None
                        and _ts(p["updated_at"]) < _ts(row["pushed_at"])):
                    continue
                for src, dst in (("progress", "progress"), ("state", "push_state"),
                                 ("step", "push_step"), ("message", "push_message")):
                    if src in p:
                        row[dst] = p[src]
                if p.get("updated_at"):
                    row["pushed_at"] = p["updated_at"]
                row["push_source"] = "http"

        # ---- /api/push：agent 主动上报进度（HTTP 加速通道）----
        def serve_cluster_get(self):
            state, running = load_cluster_state()
            self._send_json(200, {"ok": True, "running": running, "state": state})

        def _merge_cluster(self, rows):
            """把集群里的实时进度覆盖到快照行上。

            与 _merge_pushed 同一套规则：只有更新（updated_at 不早于 git 快照里的
            pushed_at）才覆盖，避免一份旧集群状态把新进度顶回去。
            """
            state, _running = load_cluster_state()
            progress = cluster_progress_map(state)
            if not progress:
                return
            for row in rows:
                if not isinstance(row, dict):
                    continue
                p = progress.get(row.get("id"))
                if not isinstance(p, dict):
                    continue
                p_ts = _ts(p.get("updated_at"))
                row_ts = _ts(row.get("pushed_at"))
                if p_ts is not None and row_ts is not None and p_ts < row_ts:
                    continue
                for src, dst in (("progress", "progress"), ("state", "push_state"),
                                 ("step", "push_step"), ("message", "push_message")):
                    if p.get(src) not in (None, ""):
                        row[dst] = p[src]
                if p.get("updated_at"):
                    row["pushed_at"] = p["updated_at"]
                row["push_source"] = "cluster"

        def _merge_artifacts(self, rows):
            """把「本机产物归属」摊平到每一行（T-0602）。

            来源只认快照行里 `hive status --json` 已经算好的 `machine` 字典 ——
            服务端不重新读卡、不猜：没有 `artifacts_on` 的行一个字段都不加，
            旧快照的响应体逐字节不变。看板据此画橙色「本机产物」标记，
            悬停展示 `artifacts_on`（前端不在本卡允许路径内，见 docs）。
            """
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                machine = row.get("machine")
                if not isinstance(machine, dict):
                    continue
                who = str(machine.get("artifacts_on") or "").strip()
                for op in ("!=", ">=", "="):
                    if who.startswith(op):
                        who = who[len(op):].strip()
                        break
                if who:
                    row["artifacts_on"] = who
                    row["local_artifacts"] = True

        def serve_push(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "顶层必须是对象"})
                return
            tid = (body.get("task") or body.get("tid") or "").strip()
            if not TID_RE.match(tid):
                self._send_json(400, {"ok": False, "error": "task 不合法: %s" % tid})
                return
            agent = (body.get("agent") or "").strip()
            if agent and not AGENT_NAME_RE.match(agent):
                self._send_json(400, {"ok": False, "error": "agent 不合法: %s" % agent})
                return
            prog = body.get("progress")
            try:
                prog = None if prog is None else max(0, min(100, int(prog)))
            except (TypeError, ValueError):
                prog = None
            data = load_pushed()
            cur = data[tid] if isinstance(data.get(tid), dict) else {}
            cur["task"] = tid
            if agent:
                cur["agent"] = agent
            if body.get("state"):
                cur["state"] = str(body["state"])
            if prog is not None:
                cur["progress"] = prog
            if body.get("step"):
                cur["step"] = str(body["step"])
            if body.get("message"):
                cur["message"] = str(body["message"])
            cur["updated_at"] = body.get("updated_at") or _iso_now()
            data[tid] = cur
            save_pushed(data)
            self._send_json(200, {"ok": True, "pushed": cur})

        # ---- /api/chat：跨机留言（读免鉴权，写要 token，与 /api/task 同口径）----
        def serve_chat_get(self):
            q = parse_qs(urlparse(self.path).query)
            try:
                since = float((q.get("since") or ["0"])[0] or 0)
            except (TypeError, ValueError):
                since = 0.0
            try:
                limit = int((q.get("limit") or ["200"])[0] or 200)
            except (TypeError, ValueError):
                limit = 200
            limit = max(1, min(limit, 500))
            scope = (q.get("scope") or [""])[0]
            ok, body = _cluster_chat_http(
                "GET", {"since": "%.6f" % since, "limit": str(limit), "scope": scope})
            if ok and isinstance(body, dict) and body.get("ok"):
                self._send_json(200, {
                    "ok": True, "source": "cluster",
                    "messages": body.get("messages") or [],
                    "last_epoch": body.get("last_epoch") or 0.0,
                })
                return
            # 集群没跑：退回本地文件。看板因此永远有得看、有得发。
            msgs = chat_local_read(since=since, scope=scope, limit=limit)
            self._send_json(200, {
                "ok": True, "source": "local", "offline": True,
                "messages": msgs,
                "last_epoch": max([float(m.get("epoch") or 0) for m in msgs] or [0.0]),
            })

        def serve_chat_post(self):
            length = self._read_length()
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "顶层必须是对象"})
                return
            who = self.require_write_auth()
            if who is None:
                return
            text = str(body.get("text") or "").strip()
            if not text:
                self._send_json(400, {"ok": False, "error": "text 不能为空"})
                return
            scope = norm_chat_scope(body.get("scope"))
            kind = str(body.get("kind") or "note")
            if kind not in CHAT_KINDS:
                kind = "note"
            sender = str(body.get("from") or "").strip()
            if not sender:
                agent = str((who or {}).get("agent") or "").strip()
                sender = ("human:%s" % agent) if agent and agent != "loopback" else "human"
            payload = {
                "text": text[:CHAT_MAX_TEXT],
                "from": sender,
                "scope": scope,
                "kind": kind,
                "reply_to": str(body.get("reply_to") or ""),
            }

            # 计划指令（/plan … 或 @command:plan …）：不当作普通留言存掉，
            # 先执行再把「指令 + 结果」作为一条系统留言发回同一频道 ——
            # 这样即使发起的人关了页面，频道里也留得下这次操作的痕迹。
            try:
                ps = plan_module()
                is_cmd = ps.looks_like_plan_command(text)
            except ImportError:
                ps, is_cmd = None, False
            if is_cmd:
                self.serve_plan_command(text, ps, who, scope, sender)
                return

            ok, resp = _cluster_chat_http("POST", None, payload)
            if ok and isinstance(resp, dict) and resp.get("ok") and resp.get("message"):
                append_audit({"action": "chat.post", "ok": True, "agent": sender,
                              "source": self.client_address[0],
                              "detail": "%s %s" % (scope, payload["text"][:60])})
                self._send_json(200, {"ok": True, "source": "cluster",
                                      "message": resp["message"]})
                return
            msg = self.deliver_chat_local(payload)
            if msg is None:
                self._send_json(500, {"ok": False, "error": "本地留言文件写不进去"})
                return
            self._send_json(200, {"ok": True, "source": "local", "offline": True,
                                  "message": msg})

        def deliver_chat_local(self, payload):
            msg = {
                "id": "%s-%d" % (socket.gethostname().split(".")[0], time.time_ns()),
                "ts": _iso_now(),
                "epoch": time.time(),
                "from": payload["from"],
                "node": "dashboard-local",
                "node_name": "local",
                "scope": payload["scope"],
                "kind": payload.get("kind") or "note",
                "text": payload["text"],
                "reply_to": payload.get("reply_to") or "",
            }
            return msg if chat_local_append(msg) else None

        def post_chat_note(self, text, scope, sender="hive-plan"):
            """把一条系统留言发到频道：先试集群，集群不在就落本地。"""
            payload = {"text": text[:CHAT_MAX_TEXT], "from": sender, "scope": scope,
                       "kind": "note", "reply_to": ""}
            ok, resp = _cluster_chat_http("POST", None, payload)
            if ok and isinstance(resp, dict) and resp.get("ok"):
                return resp.get("message")
            return self.deliver_chat_local(payload)

        def serve_plan_command(self, text, ps, who, scope, sender):
            """执行一条计划指令：结果既写审计，也作为一条系统留言回到频道。"""
            who = _plan_actor(who)
            result = ps.run_command(text, who, load_status_map(status_path))
            ok = bool(result.get("ok"))
            if ok:
                reply = "📋 %s" % (result.get("message") or "计划指令已执行")
            else:
                reply = "📋 计划指令失败：%s\n%s" % (result.get("error") or "未知原因",
                                                  result.get("usage") or "")
            self.post_chat_note(reply, scope)
            append_audit({"action": "chat.plan-cmd", "ok": ok, "agent": sender,
                          "role": who.get("role"), "source": self.client_address[0],
                          "plan": ((result.get("plan") or {}).get("id") or ""),
                          "detail": text[:120]})
            if not ok:
                self._send_json(result.get("code") or 400, {
                    "ok": False, "error": result.get("error") or "计划指令失败",
                    "usage": result.get("usage") or ""})
                return
            self._send_json(200, {"ok": True, "plan_command": True,
                                  "message": result.get("message") or "",
                                  "plan": result.get("plan"),
                                  "reply": reply})

        # ---- /api/plans：任务计划（计划 Tab 的唯一读写口）----
        #
        # 读：GET /api/plans[?include_deleted=1&status=active]
        #     顺带按当前快照做一次自动完成同步（满足规则的计划直接进「已完成」），
        #     这样哪怕页面关着，agent 交完最后一张卡再打开也能看到计划已完成。
        # 写：POST /api/plans {action, ...}；权限 = 创建者本人 或 controller。
        def serve_plans_get(self):
            q = parse_qs(urlparse(self.path).query)
            include_deleted = (q.get("include_deleted") or ["0"])[0] in ("1", "true", "yes")
            status = (q.get("status") or [""])[0].strip() or None
            try:
                ps = plan_module()
            except ImportError as exc:
                self._send_json(500, {"ok": False, "error": "计划模块不可用: %s" % exc})
                return
            tasks_by_id = load_status_map(status_path)
            consumed = self.consume_plan_commands(ps, tasks_by_id)
            try:
                _progress, auto_events = ps.sync_progress_events(tasks_by_id)
                for ev in auto_events:
                    # 自动完成也是一次状态变更：写一行审计，事后能解释「谁把它完成的」。
                    # T-0607：带上 auto=series:<name> 与触发瞬间的卡终态快照。
                    append_audit({"action": "plan.auto-complete", "plan": ev.get("plan"),
                                  "ok": True, "agent": "rule", "role": "system",
                                  "source": self.client_address[0],
                                  "auto": ev.get("auto") or "task_ids",
                                  "snapshot": ev.get("snapshot") or {},
                                  "detail": "自动完成（%s）：关联任务与系列均已完成"
                                            % (ev.get("auto") or "task_ids")})
                items = ps.list_plans(tasks_by_id, include_deleted=include_deleted,
                                     status=status)
            except ps.PlanError as exc:
                self._send_json(exc.code, {"ok": False, "error": exc.message})
                return
            except OSError as exc:
                self._send_json(500, {"ok": False, "error": "计划文件读写失败: %s" % exc})
                return
            # T-0605：计划 Tab 同样尊重项目选择——计划关联的任务只要有一张
            # 落在当前项目集合里就展示；还没挂任务的计划不归任何组，默认保留
            # （否则「刚建的组计划」会立刻从默认视图里消失）。
            p_mode, p_names = parse_project_query(q)
            items = self.filter_plans(items, p_mode, p_names)
            counts = {"active": 0, "completed": 0, "closed": 0}
            for plan in items:
                if plan["status"] in counts:
                    counts[plan["status"]] += 1
            payload = {"ok": True, "plans": items, "counts": counts,
                       "source": "plan_store"}
            if consumed:
                payload["commands"] = consumed
            self._send_json(200, payload)

        def filter_plans(self, items, mode, names):
            """计划按项目过滤：关联任务只要有一张在当前集合里就留下。"""
            wanted = project_filter_set(mode, names)
            if wanted is None:
                return items
            index = project_index()
            out = []
            for plan in items:
                tids = [str(t) for t in (plan.get("task_ids") or [])]
                if not tids:
                    out.append(plan)
                    continue
                if any(project_of_tid(t, index) in wanted for t in tids):
                    out.append(plan)
            return out

        def consume_plan_commands(self, ps, tasks_by_id):
            """把集群留言里新到的计划指令执行掉（任意机器发的都算）。

            agent 走 `hive chat post` / MCP，消息直接进集群、不经过看板输入框；
            计划真身只在本机，所以由看板在读留言时补上这一步。

            增量游标：只问「上次之后」的留言。首次运行直接把游标推到当前最新，
            **不**回头执行历史留言 —— 否则一装上就会把几个月前聊天里随手写的
            `/plan …` 全部重放一遍。消息 id 账本是第二道保险（防止游标丢失后重放）。
            """
            global _INBOUND_CURSOR, _INBOUND_READY
            since = _INBOUND_CURSOR
            try:
                ok, body = _cluster_chat_http(
                    "GET", {"since": "%.6f" % since, "limit": "200"})
                if not ok or not isinstance(body, dict) or not body.get("ok"):
                    return []
                msgs = body.get("messages") or []
                last = float(body.get("last_epoch") or 0.0)
                if not _INBOUND_READY:
                    # 首次：只记位置，不执行历史
                    _INBOUND_READY = True
                    _INBOUND_CURSOR = max(last, since)
                    return []
                if not msgs:
                    _INBOUND_CURSOR = max(last, since)
                    return []
                results = ps.apply_inbound(msgs, tasks_by_id)
                _INBOUND_CURSOR = max([last, since] + [
                    float(m.get("epoch") or 0) for m in msgs if isinstance(m, dict)])
            except Exception as exc:  # noqa: BLE001  指令消费失败不能拖垮读接口
                sys.stderr.write("[hive-dashboard] 计划指令消费失败: %s\n" % exc)
                return []
            for res in results:
                append_audit({"action": "chat.plan-cmd", "ok": bool(res.get("ok")),
                              "agent": res.get("from"), "role": "inbound",
                              "plan": ((res.get("plan") or {}).get("id") or ""),
                              "msg": res.get("message_id"),
                              "detail": (res.get("message") or res.get("error") or "")[:200]})
                if res.get("ok"):
                    self.post_chat_note("📋 %s" % res.get("message"), res.get("scope") or "hall")
            return [{"id": r.get("message_id"), "ok": bool(r.get("ok")),
                     "message": r.get("message") or r.get("error") or ""} for r in results]

        # ---- /api/series：系列只读聚合（系列 Tab 的唯一读口）----
        #
        # 系列不是调度单元：这里只读快照、每次现算，不落库、不写审计、不鉴权。
        # 状态快照行里 project 缺省不写（默认组零迁移），这里统一补成 default。
        def serve_series_get(self):
            q = parse_qs(urlparse(self.path).query)
            name = (q.get("name") or [""])[0].strip()
            try:
                import hive_series as hs
            except ImportError as exc:
                self._send_json(500, {"ok": False, "error": "系列模块不可用: %s" % exc})
                return
            rows = {}
            for tid, rec in load_status_map(status_path).items():
                row = dict(rec)
                row["id"] = tid
                row["project"] = str(rec.get("project") or "default")
                rows[tid] = row
            groups = hs.collect(rows)

            # T-0607：系列完成但没有计划挂它时，给看板一个「可归档到计划」的钩子。
            # 计划真身仍只在 plan_store；这里只读系列名做反向索引。
            plan_refs = {}
            try:
                ps = plan_module()
                for plan in ps.list_plans({}, include_deleted=False):
                    for series_name in (plan.get("series") or []):
                        plan_refs.setdefault(series_name, []).append(plan["id"])
            except Exception:  # noqa: BLE001  计划读失败不该拖垮系列只读接口
                plan_refs = {}

            def one(s):
                item = s.to_dict()
                item["range"] = s.range_text()
                item["last_activity"] = hs.last_activity(s, rows)
                done, total = hs.verify_progress(s, rows)
                item["verify_done"], item["verify_total"] = done, total
                item["progress"] = {"done": s.by_state.get("done", 0),
                                    "total": s.count}
                item["member_rows"] = hs.detail_rows(s, rows)
                item["plan_ids"] = list(plan_refs.get(s.name) or [])
                item["can_archive"] = bool(s.complete and not item["plan_ids"])
                return item

            if name:
                s = groups.get(name)
                if s is None:
                    self._send_json(404, {"ok": False, "error": "没有系列 %s" % name})
                    return
                self._send_json(200, {"ok": True, "series": one(s)})
                return
            items = [one(groups[n]) for n in sorted(groups)]
            self._send_json(200, {"ok": True, "series": items, "count": len(items)})

        def serve_plans_post(self):
            length = self._read_length()
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "顶层必须是对象"})
                return

            action = str(body.get("action") or "").strip()
            who = self.require_write_auth()
            if who is None:
                append_audit({"action": "plan.%s" % (action or "?"), "ok": False,
                              "source": self.client_address[0], "detail": "未鉴权"})
                return
            who = _plan_actor(who)

            try:
                ps = plan_module()
            except ImportError as exc:
                self._send_json(500, {"ok": False, "error": "计划模块不可用: %s" % exc})
                return

            # 展开结果 / 待核验原因都要看当前快照；读失败就按空表算（不拦写）。
            tasks_by_id = load_status_map(status_path)
            plan_id = str(body.get("plan_id") or body.get("id") or "").strip()
            audit_base = {"action": "plan.%s" % (action or "?"), "plan": plan_id,
                          "agent": who.get("agent"), "role": who.get("role"),
                          "source": self.client_address[0]}
            try:
                if action == "create":
                    plan = ps.create_plan(
                        body.get("prefix"), body.get("title"),
                        body.get("description") or "",
                        task_ids=body.get("task_ids"),
                        created_by=who.get("agent"),
                        pinned=bool(body.get("pinned")),
                        auto_complete=body.get("auto_complete") is not False,
                        series=body.get("series"),
                        require_series_verify=bool(body.get("require_series_verify")))
                    append_audit({**audit_base, "plan": plan["id"], "ok": True,
                                  "detail": "新建 %s %s" % (plan["prefix"], plan["title"])})
                    self._send_json(200, {"ok": True, "plan": plan,
                                          "expansion": ps.expansion_of(plan, tasks_by_id)})
                    return
                if action == "update":
                    fields = body.get("fields")
                    if not isinstance(fields, dict):
                        # 也允许把字段直接铺在顶层（前端表单更省事）
                        fields = {k: body[k] for k in
                                  ("prefix", "title", "description", "task_ids",
                                   "pinned", "auto_complete", "status", "series",
                                   "require_series_verify") if k in body}
                    plan = ps.update_plan(plan_id, who, fields)
                    append_audit({**audit_base, "ok": True,
                                  "detail": "更新 %s" % ",".join(sorted(fields.keys()))})
                    self._send_json(200, {"ok": True, "plan": plan,
                                          "expansion": ps.expansion_of(plan, tasks_by_id)})
                    return
                if action == "link":
                    # 与留言指令 `@command:plan link P-0001 系列=<name>` 共用
                    # plan_store.link_series，脚本与按钮不会有两套语义。
                    plan = ps.link_series(plan_id, who, body.get("series"))
                    added = plan.pop("series_added", [])
                    append_audit({**audit_base, "ok": True,
                                  "detail": "关联系列 %s（新增 %d）"
                                            % ("、".join(plan.get("series") or []), len(added))})
                    self._send_json(200, {"ok": True, "plan": plan,
                                          "expansion": ps.expansion_of(plan, tasks_by_id),
                                          "series_added": added})
                    return
                if action == "complete":
                    plan = ps.complete_plan(plan_id, who)
                elif action == "close":
                    plan = ps.close_plan(plan_id, who)
                elif action == "delete":
                    plan = ps.delete_plan(plan_id, who, confirm=bool(body.get("confirm")))
                elif action in ("pin", "unpin"):
                    plan = ps.set_pinned(plan_id, who, action == "pin")
                else:
                    append_audit({**audit_base, "ok": False, "detail": "不支持的动作"})
                    self._send_json(400, {"ok": False,
                                          "error": "不支持的计划操作: %s" % (action or "（空）")})
                    return
            except ps.PlanError as exc:
                append_audit({**audit_base, "ok": False, "code": exc.code,
                              "detail": exc.message})
                self._send_json(exc.code, {"ok": False, "error": exc.message})
                return
            except OSError as exc:
                append_audit({**audit_base, "ok": False, "detail": "写盘失败"})
                self._send_json(500, {"ok": False, "error": "计划文件写入失败: %s" % exc})
                return
            append_audit({**audit_base, "ok": True,
                          "detail": "%s %s" % (plan["id"], plan["title"])})
            self._send_json(200, {"ok": True, "plan": plan})

        # ---- /api/task：看板按钮 -> 调用 hive CLI 真正执行任务操作 ----
        def serve_task_post(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "顶层必须是对象"})
                return

            action = body.get("action")
            tid = (body.get("tid") or "").strip()
            if action not in TASK_ACTIONS:
                self._send_json(400, {"ok": False, "error": "不支持的操作: %s" % action})
                return
            if not TID_RE.match(tid):
                self._send_json(400, {"ok": False, "error": "任务号不合法: %s" % tid})
                return
            who = self.require_write_auth()
            if who is None:
                append_audit({"action": action, "task": tid, "ok": False,
                              "source": self.client_address[0], "detail": "未鉴权"})
                return
            # close/reopen 是不可逆或半不可逆的运维动作，只许 controller 角色做；
            # 搁置三件套同理（会影响 agent 能领到什么卡）。
            # retry/unassign 退回待领取，worker 角色自己做自己的卡也合理。
            if action in ("close", "reopen") + SHELF_ACTIONS and not self.is_controller(who):
                self._send_json(403, {
                    "ok": False,
                    "error": "%s 需要 controller 角色（当前 %s）"
                             % (action, who.get("agent") or "?")})
                append_audit({"action": action, "task": tid, "ok": False,
                              "agent": who.get("agent"), "detail": "角色不足"})
                return

            note = str(body.get("note") or body.get("reason") or "看板操作")
            argv = hive_argv()
            if action == "close":
                # 有 result 记 done、没有记 closed（作废）由 hive 自己判定；
                # 前端要"强制完成/强制作废"时显式传 done=true/false。
                argv += ["close", tid, "--note", note]
                forced = body.get("done")
                if forced is True:
                    argv += ["--as-done"]
                elif forced is False:
                    argv += ["--as-cancelled"]
            elif action == "retry":
                # agent 可选：不传就是「原 agent 用原分支重跑」（hive retry 保留 owner）
                agent = (body.get("agent") or "").strip()
                if agent and not AGENT_NAME_RE.match(agent):
                    self._send_json(400, {"ok": False,
                                          "error": "agent 不合法: %s" % agent})
                    return
                argv += ["retry", tid]
                if agent:
                    argv += ["--agent", agent]
                if body.get("fresh") is True:
                    argv += ["--fresh"]
            elif action == "reopen":
                argv += ["reopen", tid, "--reason", note]
            elif action in SHELF_ACTIONS:
                # 搁置 / 取消搁置 / 另立新卡：前两个走独立 CLI，第三个是
                # unshelve --spawn-new（原卡保持搁置，只派生一张新 ready 卡）。
                argv += ["shelve" if action == "shelve" else "unshelve",
                         tid, "--reason", note]
                if action == "respawn":
                    title = str(body.get("title") or "").strip()
                    # 标题会原样写进卡面 frontmatter，换行/控制字符能把 YAML 打坏
                    if (not title or len(title) > SHELF_TITLE_MAX
                            or any(ord(c) < 32 for c in title)):
                        self._send_json(400, {
                            "ok": False,
                            "error": "新卡标题不能为空、不能含控制字符，且不超过 %d 字"
                                     % SHELF_TITLE_MAX})
                        return
                    argv += ["--spawn-new", "--title", title]
            else:  # unassign
                argv += ["unassign", tid, "--reason", note]

            op_timeout = _hive_op_timeout()
            try:
                proc = subprocess.run(argv, capture_output=True, text=True,
                                     encoding="utf-8", env=DETACHED_PYTHON_ENV,
                                     timeout=op_timeout, **no_window_kwargs())
            except FileNotFoundError:
                append_audit({"action": action, "task": tid, "ok": False,
                              "agent": who.get("agent"), "detail": "找不到 hive.py"})
                self._send_json(500, {"ok": False, "error": "找不到 hive.py: %s" % HIVE_PY})
                return
            except subprocess.TimeoutExpired:
                append_audit({"action": action, "task": tid, "ok": False,
                              "agent": who.get("agent"), "detail": "超时"})
                self._send_json(504, {"ok": False,
                                      "error": "操作超时（%d 秒）" % op_timeout})
                return

            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            if proc.returncode != 0:
                append_audit({"action": action, "task": tid, "ok": False,
                              "agent": who.get("agent"), "note": note,
                              "code": proc.returncode,
                              "detail": (err or out or "")[-300:],
                              "source": self.client_address[0]})
                self._send_json(200, {"ok": False, "code": proc.returncode,
                                      "error": (err or out or "命令执行失败")[-600:]})
                return
            append_audit({"action": action, "task": tid, "ok": True,
                          "agent": who.get("agent"), "role": who.get("role"),
                          "note": note, "source": self.client_address[0]})
            # 成功：重新生成状态文件，让看板即时反映变化
            self._refresh_status()
            resp = {"ok": True, "output": out[-600:]}
            # 另立新卡时把新任务号回给前端，toast 里能直接点出来
            m = re.search(r"NEW_TASK=(T-\d{4,})", out)
            if m:
                resp["new_task"] = m.group(1)
            self._send_json(200, resp)

        # ---- /api/upgrade：集群升级（主控发布 / 子节点检索与升级）----
        def _run_hive(self, args, timeout=None):
            """跑一条 hive CLI，返回 (rc, stdout, stderr)。"""
            if timeout is None:
                timeout = _hive_op_timeout()
            proc = subprocess.run(hive_argv(*args), capture_output=True,
                                  text=True, encoding="utf-8",
                                  env=DETACHED_PYTHON_ENV, timeout=timeout,
                                  **no_window_kwargs())
            return (proc.returncode, (proc.stdout or "").strip(),
                    (proc.stderr or "").strip())

        def serve_upgrade_get(self):
            """只读：本地版本、主控发布版本、是否可升级（与 /api/status 同口径免鉴权）。"""
            try:
                rc, out, err = self._run_hive(
                    ["upgrade", "status", "--json"], timeout=60)
            except subprocess.TimeoutExpired:
                self._send_json(200, {"ok": False, "error": "查询升级信息超时"})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(200, {"ok": False, "error": "查询失败: %s" % exc})
                return
            if rc != 0 or not out:
                self._send_json(200, {"ok": False,
                                      "error": (err or out or "查询失败")[-600:]})
                return
            try:
                data = json.loads(out)
            except ValueError:
                self._send_json(200, {"ok": False, "error": "hive 返回非 JSON"})
                return
            # 只有 controller（或回环免鉴权）才显示「发布升级」按钮，
            # 免得子节点看板上挂一个点了就 403 的按钮。
            can_publish = False
            try:
                if write_auth == "off":
                    can_publish = True
                else:
                    who = _resolve_dashboard_token(self.client_token())
                    can_publish = bool(who) and self.is_controller(who)
            except Exception:  # noqa: BLE001
                can_publish = False
            self._send_json(200, {"ok": True, "upgrade": data,
                                  "can_publish": can_publish})

        def serve_upgrade_post(self):
            length = self._read_length()
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError as exc:
                self._send_json(400, {"ok": False,
                                      "error": "请求体不是合法 JSON: %s" % exc})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "顶层必须是对象"})
                return
            action = str(body.get("action") or "").strip()
            if action not in UPGRADE_POST_ACTIONS:
                self._send_json(400, {"ok": False,
                                      "error": "不支持的操作: %s" % action})
                return
            who = self.require_write_auth()
            if who is None:
                append_audit({"action": "upgrade:" + action, "ok": False,
                              "source": self.client_address[0], "detail": "未鉴权"})
                return
            # 发布升级会改变整个集群的基线，只许 controller；
            # apply 是本机运维动作，有写权限即可（子节点不一定有 controller token）。
            if action in ("publish", "rollout") and not self.is_controller(who):
                self._send_json(403, {
                    "ok": False,
                    "error": "%s 需要 controller 角色（当前 %s）"
                             % (action, who.get("agent") or "?")})
                append_audit({"action": "upgrade:" + action, "ok": False,
                              "agent": who.get("agent"),
                              "source": self.client_address[0],
                              "detail": "角色不足"})
                return

            argv = ["upgrade", action, "--json"]
            if action == "apply" and body.get("yes") is True:
                argv.append("--yes")
            if action == "rollout":
                # 看板上的「一键节点升级」要真的让新版本生效：只换代码不重启，
                # 集群面板的版本列不会变，看起来就像「点了没反应」。
                if body.get("restart") is not False:
                    argv.append("--restart")
                if body.get("yes") is True:
                    argv.append("--yes")
            if action == "publish":
                notes = str(body.get("notes") or "").strip()
                if notes:
                    if len(notes) > 500 or any(ord(c) < 9 for c in notes):
                        self._send_json(400, {
                            "ok": False,
                            "error": "变更说明过长或含控制字符（上限 500 字）"})
                        return
                    argv += ["--notes", notes]
            # rollout 要把每台节点都跑一遍 fetch+ff，300 秒只够两三台；
            # 按节点数放宽，但仍然有上限（别让一个点了不返回的请求挂死线程）。
            op_timeout = UPGRADE_TIMEOUT
            if action == "rollout":
                op_timeout = min(UPGRADE_ROLLOUT_TOTAL_TIMEOUT,
                                 UPGRADE_TIMEOUT * 4)
            try:
                rc, out, err = self._run_hive(argv, timeout=op_timeout)
            except subprocess.TimeoutExpired:
                append_audit({"action": "upgrade:" + action, "ok": False,
                              "agent": who.get("agent"),
                              "source": self.client_address[0], "detail": "超时"})
                self._send_json(504, {"ok": False,
                                      "error": "升级操作超时（%d 秒）"
                                               % op_timeout})
                return
            data = None
            if out.startswith("{"):
                try:
                    data = json.loads(out)
                except ValueError:
                    data = None
            append_audit({"action": "upgrade:" + action, "ok": rc == 0,
                          "agent": who.get("agent"), "role": who.get("role"),
                          "code": rc, "detail": (err or out or "")[-300:],
                          "source": self.client_address[0]})
            if rc == 0:
                try:
                    self._refresh_status()
                except Exception:  # noqa: BLE001
                    pass
            self._send_json(200, {"ok": rc == 0, "code": rc, "data": data,
                                  "output": out[-800:], "error": err[-600:]})

        def _refresh_status(self):
            """操作成功后重跑 `hive status --json` 覆盖状态文件，使看板即时更新。"""
            try:
                proc = subprocess.run(
                    hive_argv("status", "--json"),
                    capture_output=True, text=True, encoding="utf-8",
                    env=DETACHED_PYTHON_ENV, timeout=_hive_op_timeout(),
                    **no_window_kwargs())
                if proc.returncode == 0 and proc.stdout.strip():
                    write_status_atomic(status_path, proc.stdout)
                else:
                    sys.stderr.write("[hive-dashboard] 状态重生成失败 rc=%s\n"
                                     % proc.returncode)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write("[hive-dashboard] 状态重生成异常: %s\n" % exc)

        # ---- 日志：静音常规访问，只保留 4xx/5xx ----
        def log_message(self, fmt, *args):
            if getattr(self, "_last_code", 200) >= 400:
                sys.stderr.write("[hive-dashboard] %s\n" % (fmt % args))

    return HiveHandler


def main(argv=None):
    parser = argparse.ArgumentParser(description="蜂巢 Hive 看板静态服务器（零依赖）")
    parser.add_argument("--status", default="sample-status.json",
                        help="hive status --json 导出的状态文件路径（默认 sample-status.json）")
    parser.add_argument("--port", type=int, default=DEFAULT_DASHBOARD_PORT,
                        help=f"监听端口（默认 {DEFAULT_DASHBOARD_PORT}）")
    parser.add_argument("--host", default=None,
                        help="监听地址（默认 $HIVE_DASHBOARD_HOST，缺省 0.0.0.0；"
                             "收回本机写 127.0.0.1）")
    parser.add_argument("--auto-refresh", dest="auto_refresh", action="store_true",
                        help="后台定期跑 hive status --json 重生成状态文件（辅通道）")
    parser.add_argument("--refresh-interval", dest="refresh_interval", type=int, default=30,
                        help="--auto-refresh 的间隔秒数（默认 30，最小 5）")
    parser.add_argument("--auth", choices=["auto", "on", "off"], default=None,
                        help="写操作鉴权：auto=非回环绑定就要 token（默认）、"
                             "on=始终要 token、off=关闭（也可用 $HIVE_DASH_AUTH）")
    args = parser.parse_args(argv)

    # 绑定地址：命令行 > 环境变量 > hive_ports 默认值（不在本文件写第二套默认）
    if not args.host:
        args.host = (os.environ.get(DASHBOARD_HOST_ENV) or "").strip() \
            or DEFAULT_DASHBOARD_HOST

    if args.auth:
        os.environ[AUTH_MODE_ENV] = args.auth
    write_auth = _auth_mode(args.host)

    status_path = str(Path(args.status).expanduser())
    if args.auto_refresh:
        threading.Thread(target=refresh_loop,
                         args=(status_path, args.refresh_interval), daemon=True).start()
        print("自动刷新: 每 %d 秒重生成状态文件" % max(5, args.refresh_interval))
    handler = build_handler(status_path, write_auth=write_auth)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), handler)

    print("http://%s:%d" % ("127.0.0.1" if args.host in ("0.0.0.0", "") else args.host, args.port))
    print("状态文件: %s" % status_path)
    if write_auth == "off":
        print("写操作: 免鉴权（本机回环）")
    else:
        print("写操作: 需要 token（hive agent enroll <controller> 生成，右上角登录）")
        print("审计日志: %s" % _audit_log_path())
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""hive MCP server —— 让任意 agent 通过 MCP 查阅任务、申请任务、提交、终止任务。

协议层零第三方依赖：用标准库直接实现 MCP 的 stdio JSON-RPC 传输
（换行分隔的 JSON-RPC 2.0）。日志一律走 stderr，stdout 只吐协议报文。

启动：

    python3 mcp_server.py --agent fb88-dsh
    python3 mcp_server.py --agent workbuddy --dir ~/.hive/clones/mcp-workbuddy

身份模型：一个 server 进程 = 一个 agent。**所有写操作只作用在这个 agent 自己身上**
——不能替别人领卡、不能替别人提交、不能终止别人的租约。这点由代码强制，不靠自觉。

安全约定：server 默认用自己独占的协调仓库 clone（`~/.hive/clones/mcp-<agent>`），
因为 worker 初始化时会 `reset --hard origin/main`；共用主工作区会把人未提交的改动冲掉。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hive import (  # noqa: E402
    DEFAULT_STATE, HANDOFF_STATES, IDENT, PRIORITY_ORDER, SHELVED_STATE,
    VERSION, Hive,
    HiveError, StoreCallError, Worker,
    _claim_holder, _verify_verdict, claim_backend, commit_file_to_ref, git, iso,
    lease_until_iso, local_repo_path, now, parse_iso, rev_parse, store_lease,
    submit_job_status, submit_job_tail, worktree_root,
)
from mcp_cache import build_task_rows  # noqa: E402
try:  # T-0186 的纯逻辑模块；残缺部署（只拷 hive.py）时该工具报错而非整体崩
    import pending_matcher as pm  # noqa: E402
except ImportError:  # pragma: no cover
    pm = None

PROTOCOL_VERSION = "2024-11-05"
# T-1060：local_repo_path 结果进程内缓存，键 (repo, agent)。
# 只缓存「本机能否解析到该仓」的布尔结论；不跨进程共享，避免陈旧路径。
_REPO_AVAILABLE_CACHE: dict[tuple[str, str], bool] = {}
# controller（总控）角色：多了 land/close/retry/assign/dispatch/gc 这些
# 会改动 main 的工具。默认 worker 角色看不到它们。
CONTROLLER_TOOLS = ("hive_land", "hive_close", "hive_retry", "hive_assign",
                    "hive_dispatch", "hive_gc", "hive_watchdog")
SERVER_INFO = {"name": "hive", "version": VERSION}

# --------------------------------------------------------------------------- #
# 工具定义
# --------------------------------------------------------------------------- #

TOOLS: list[dict] = [
    {
        "name": "hive_whoami",
        "description": "我是谁：agent 登记信息（模式/能力/仓库/并发上限）＋ 我名下和我能领的任务。干活前先调一次。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "hive_list_tasks",
        "description": "列出任务卡。默认列全部，可按 state / repo 过滤，或只看自己的。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {"type": "string",
                          "description": "按状态过滤：ready / assigned / running / done（空=全部）"},
                "repo": {"type": "string", "description": "按代码仓过滤（空=全部）"},
                "mine_only": {"type": "boolean", "default": False,
                              "description": "只看 owner 或 claim 属于我的卡"},
                "limit": {"type": "integer", "default": 50, "description": "最多返回几条"},
            },
            "required": [],
        },
    },
    {
        "name": "hive_get_task",
        "description": "看一张卡的完整内容：frontmatter、任务说明正文、允许修改的 paths、验收命令、当前租约与结果。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "任务号，如 T-0110"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_next",
        "description": "给我推荐一张现在就能干的卡：按优先级排序，跳过依赖未就绪、能力不匹配、仓库没登记、已被别人领走的。只推荐，不领取。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "hive_list_pending",
        "description": "列出我现在能领的卡（ready 且无人持有），按匹配分数排序并附理由。不给 agent 时返回全部可领卡；给了就按该 agent 的能力/仓库/依赖打分排序。只读，不 claim。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "可选：按这个 agent 打分排序（默认用当前身份）"},
                "limit": {"type": "integer", "default": 20, "description": "最多返回几条"},
            },
            "required": [],
        },
    },
    {
        "name": "hive_claim",
        "description": "申请并领取一张卡：把卡指派给我、推 claim 租约分支（抢锁，抢不到会明确告诉你）、备好独立 worktree 和任务提示词。返回工作目录与文件路径。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "任务号，如 T-0110"},
                             "force_deps": {"type": "boolean", "description": "可选：依赖未完成时人工强领（会在 store ops 留 force_deps 标记）"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_accept",
        "description": "接单（派单—接单模式）：领走派给我自己的卡。先校验派单对象（不领别人的单、不领无主单），再抢 claim 租约、备好 worktree，并在卡面写 accepted_at 留痕。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "任务号，如 T-0260"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_submit",
        "description": "提交成果：先把 worktree 的改动 commit 并推到 task/<任务号> 分支，**立即返回**（status=submitting）；卡片上的 verify 在后台进程里跑，跑完把结果写进 res/<任务号>。进度用 hive_get_task / hive_result 查 submit.phase。提交前把工作说明写进 <worktree>/.hive/summary.md（也可以在这里用 note 传）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "note": {"type": "string",
                         "description": "没写 summary.md 时用这段作为工作说明（会写进结果）"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_block",
        "description": "把一张卡挂起：等外部资源（比如 Windows 真机没装好）。挂起后 dispatch 和 worker 都会跳过它，不会再被派出去。自己手上干不下去但不该退回 ready 的卡用它。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "reason": {"type": "string", "description": "为什么挂起（写进完成备注，便于以后回溯）"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_unblock",
        "description": "解除挂起，把卡退回 ready（有 owner 的话退成 assigned）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "reason": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_abort",
        "description": "终止/放弃一张卡：释放我持有的租约，默认把卡退回 ready 让别人能领。已经出结果的卡不能终止（要先用 retry）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "reason": {"type": "string", "description": "为什么放弃（会写进提交信息，便于审计）"},
                "requeue": {"type": "boolean", "default": True,
                            "description": "是否把卡退回 ready 重新排队（False=只释放租约，卡仍归我）"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_extend_lease",
        "description": "给租约续期。GUI agent 干活慢、租约快到期时用，否则会被 gc 当成跑飞的卡回收掉。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "minutes": {"type": "integer", "default": 60, "description": "再续多少分钟"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_progress",
        "description": "中途记一笔进度，写在 worktree 的 .hive/progress.md 里（不进 git、不影响验收）。长时间任务建议定期记，方便别人接手。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "text": {"type": "string", "description": "这一笔进度的内容（追加写入）"},
            },
            "required": ["task_id", "text"],
        },
    },
    {
        "name": "hive_result",
        "description": "查一张卡的结果：状态、耗时、每条 verify 命令的退出码与输出尾部、agent 写的总结、产物分支与 head。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "任务号"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_chat_post",
        "description": (
            "留言：把一段文字发给某张卡（task_id）、某个 agent（to_agent）或所有人（都不给 = 大厅）。"
            "用途：① 我对这张卡的理解/疑问要人或其他 agent 澄清；② 我发现某个坑，提醒别的 agent；"
            "③ 把一段 prompt / 结论交给另一个任务。留言走集群，别的机器 1~2 秒内就能看到，"
            "看板上也会实时出现，对方用 hive_chat_read 读。"
            "留言不阻塞、不影响验收，但比闷头做错强。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "留言正文（可以贴整段 prompt/报错）"},
                "task_id": {"type": "string", "description": "发到某张卡的讨论线程，如 T-0231"},
                "to_agent": {"type": "string", "description": "私信某个 agent（名字见 hive_whoami）"},
                "scope": {"type": "string",
                          "description": "直接指定频道：hall / task:T-0231 / agent:名字（前两个参数优先）"},
                "kind": {"type": "string", "enum": ["note", "question", "answer"],
                         "default": "note",
                         "description": "note=说明（默认）/ question=提问 / answer=回答"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "hive_chat_read",
        "description": (
            "读留言。默认读跟我有关的：大厅 + 发给我的私信 + 我名下各卡的讨论。"
            "开工前读一次能少走很多弯路；干到一半想知道有没有人给我留话也读它。"
            "用 since_epoch 只取新的，unread_only=true 只给上次读过之后的。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "只看某张卡的讨论"},
                "scope": {"type": "string", "description": "只看某个频道：hall / task:… / agent:…"},
                "since_epoch": {"type": "number", "default": 0,
                                "description": "只要比这个 epoch 新的（返回值里带 epoch）"},
                "unread_only": {"type": "boolean", "default": False,
                                "description": "只给上次读过之后的新留言"},
                "mark_read": {"type": "boolean", "default": True,
                              "description": "读完把水位推到最新（默认 true）"},
                "limit": {"type": "integer", "default": 50, "description": "最多几条"},
            },
            "required": [],
        },
    },
    {
        "name": "hive_stats",
        "description": "吞吐与成功率：任务数、完成/失败、一次通过率、中位与 P90 耗时、按 agent 和按仓库分布。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "hive_doctor",
        "description": "给协调仓库做体检：任务卡格式、租约、结果、归档、agent 配置、inbox 是否自洽。返回问题清单。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "hive_land",
        "description": "【总控】把已完成的任务分支合入代码仓 main 并 close。默认 dry-run 只预演（会真跑一遍 merge 看会不会冲突），传 apply=true 才真的推 main。默认自动探测分支在哪个远端（origin → gitcode → github），分支不在 origin 时用 remote 显式指定。遇到冲突会返回 error 和冲突文件清单，绝不自动解冲突、绝不 force push。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号；不给就配 all=true"},
                "all": {"type": "boolean", "default": False,
                        "description": "合入所有满足条件的卡（按优先级，遇冲突停下）"},
                "apply": {"type": "boolean", "default": False,
                          "description": "false=只预演不动任何东西（默认）；true=真的推 main"},
                "remote": {"type": "string",
                           "description": "从哪个远端取分支、往哪个远端推 main；不给则自动探测"},
                "note": {"type": "string", "description": "close 时的完成备注"},
            },
            "required": [],
        },
    },
    {
        "name": "hive_close",
        "description": "【总控】关闭一张卡：归档结果到 main、删掉 claim/ 与 res/ 分支。直接执行，不可撤销。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "note": {"type": "string", "description": "完成备注"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_retry",
        "description": "【总控】重跑一张卡：清掉结果、租约和归档。有破坏性，对已 close 的卡尤其要谨慎。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "agent": {"type": "string", "description": "重新指派给谁（默认保持原 owner）"},
                "fresh": {"type": "boolean", "default": False,
                          "description": "true=从 main 重来，而不是接着上次的分支"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hive_assign",
        "description": "【总控】把一张卡指派给某个 agent（写 inbox 信号）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务号"},
                "agent": {"type": "string", "description": "agent 名"},
            },
            "required": ["task_id", "agent"],
        },
    },
    {
        "name": "hive_dispatch",
        "description": "【总控】跑一次自动分派。默认 dry-run 只出计划，传 apply=true 才写入。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "apply": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "description": "最多分派几张"},
                "agent": {"type": "string", "description": "只分派给这个 agent"},
            },
            "required": [],
        },
    },
    {
        "name": "hive_gc",
        "description": "【总控】回收过期租约。默认 dry-run 只列，传 apply=true 才真删。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "minutes": {"type": "integer", "default": 180,
                            "description": "超过多少分钟没动静算过期"},
                "apply": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    },
    {
        "name": "hive_watchdog",
        "description": "【总控】看门狗：回收死掉/孤儿/僵尸的 in-flight 卡。默认 dry-run 只报，"
                       "传 apply=true 才把候选卡退回 ready（清空 owner，放回任务池）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "minutes": {"type": "integer", "default": 0,
                            "description": "租约过期超过这么久（分钟）才回收，默认 0（立刻）"},
                "orphan_grace": {"type": "integer", "default": 30,
                                 "description": "assigned 但一直没 claim 超过这么久（分钟）才回收，默认 30（刚分派的卡在 grace 内不回收）"},
                "apply": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    },
]


# --------------------------------------------------------------------------- #
# 业务逻辑
# --------------------------------------------------------------------------- #

def ok(message: str, **details) -> dict:
    out = {"status": "success", "message": message}
    if details:
        out["details"] = details
    return out


def err(message: str, **details) -> dict:
    out = {"status": "error", "message": message}
    if details:
        out["details"] = details
    return out


@contextlib.contextmanager
def _redirect_stdout(to):
    orig = sys.stdout
    sys.stdout = to
    try:
        yield
    finally:
        sys.stdout = orig


def state_root(agent: str) -> Path:
    """worker 状态根目录。和 Worker.prepare / Hive.cmd_submit 保持同一套推导。"""
    return Path(os.environ.get("HIVE_STATE")
                or DEFAULT_STATE / "agents" / agent).expanduser()


class HiveMcp:
    """一个 agent 视角下的 hive。读操作用 Hive，写操作用 Worker（会先同步 main）。"""

    def __init__(self, hive_dir: Path, agent: str, role: str = "worker",
                 cache=None):
        self.hive_dir = hive_dir
        self.agent = agent
        self.role = role if role in ("worker", "controller") else "worker"
        self.cache = cache       # P1 hived：只读缓存；stdio 模式为 None
        self._last_sync = 0.0   # 上次 fetch+reset 的时间（见 hive() 的 TTL 说明）

    @property
    def is_controller(self) -> bool:
        return self.role == "controller"

    # -- 底层 -------------------------------------------------------------- #
    def hive(self) -> Hive:
        """拿最新的 main。

        卡片和 agent 配置是工作区文件，光 fetch 只更新远端引用 —— 必须 reset 才能真正看到
        别人刚推的卡。这个 clone 是 MCP 独占的，reset 不会冲掉任何人的东西。

        但每次工具调用都拉一次太贵（远端慢时 30~60s，客户端会误判成死锁），
        所以加了 TTL：距上次同步不足 sync_ttl() 秒就跳过。设 HIVE_MCP_SYNC_TTL=0
        可回到「每次都拉」的旧行为。
        """
        h = Hive(self.hive_dir)
        ttl = sync_ttl()
        now_s = time.time()
        if ttl <= 0 or now_s - self._last_sync >= ttl:
            h.fetch()
            git(["reset", "--hard", "-q", "origin/main"], h.dir)
            self._last_sync = now_s
        return h

    def hive_view(self):
        """只读工具用：有缓存就返回缓存视图，没有就走真实 Hive。"""
        if self.cache is not None:
            from mcp_cache import CachedHive
            return CachedHive(self.hive_dir, self.cache)
        return self.hive()

    def worker(self) -> Worker:
        # Worker.__init__ 会 fetch + reset --hard origin/main，保证写之前是最新的
        return Worker(str(self.hive_dir), self.agent)

    def worktree(self, cfg: dict, tid: str) -> Path:
        """worktree 路径必须和 Worker.prepare / Hive.cmd_submit 推导出的一样。

        走共用的 :func:`worktree_root`：`HIVE_WORKTREES` > 本机可用的 agent
        登记路径 > `HIVE_STATE/agents/<agent>/wt` 兜底。共享 agent 配置里写死
        的别的机器的盘符路径不再被当成自己机器的 worktree（T-0575）。
        """
        return worktree_root(self.agent, cfg, state_root(self.agent)) / tid

    def _rows(self, h: Hive) -> list[dict]:
        """MCP 视图行（T-1060）。

        有 ReadCache 时直接读 refresh 预算好的派生行（浅拷贝），不再每次
        对全表逐卡调 claim_info/result_info/display_state；没有缓存
        （stdio 模式）时走 mcp_cache.build_task_rows —— 与缓存**同一份实现**。
        """
        cached = getattr(h, "rows", None)
        if callable(cached):
            return cached()
        cards = h.cards()
        claims = {tid: (h.claim_info(tid) or {}) for tid in cards}
        results = {tid: (h.result_info(tid) or {}) for tid in cards}
        return build_task_rows(cards, claims, results, h.display_state)

    def _repo_available(self, cfg: dict, repo: str, h: Hive) -> bool:
        """本机能不能解析到这个仓库（按 (repo, agent) 进程内缓存，T-1060）。

        local_repo_path 会读 bindings 文件并探测文件系统；whoami 对每张
        ready 卡都跑一遍的话 500+ 卡就是几百次磁盘探测，是 292ms 抖动的主要
        来源。仓库路径在进程生命周期内不变（本机配置，非跨进程共享），
        缓存后 whoami 的能力判定就是纯计算。
        """
        key = (repo, self.agent)
        hit = _REPO_AVAILABLE_CACHE.get(key)
        if hit is None:
            try:
                local_repo_path(h, repo, cfg)
                hit = True
            except HiveError:
                hit = False
            _REPO_AVAILABLE_CACHE[key] = hit
        return hit

    def _can_do(self, cfg: dict, card: dict, h: Hive) -> tuple[bool, str]:
        """我能不能干这张卡。返回 (能/不能, 原因)。"""
        repo = card.get("repo") or ""
        # 仓库要在本机解析得到，而不是只看共享 agent 登记里有没有这个名字；
        # 本机用 HIVE_REPO_* / repo bind 指定的路径同样算「我名下」（T-0575）。
        if not self._repo_available(cfg, repo, h):
            return False, f"本机找不到仓库 {repo or '(未填)'}（用 hive repo bind 指定）"
        have = set(cfg.get("abilities") or []) | set(cfg.get("capabilities") or [])
        lack = set(card.get("needs") or []) - have
        if lack:
            return False, f"能力缺失：缺 {', '.join(sorted(lack))}"
        missing = [d for d in (card.get("depends_on") or []) if not h.dep_done(d)]
        if missing:
            return False, f"依赖未就绪：{', '.join(missing)}"
        return True, ""

    # -- 工具实现 ---------------------------------------------------------- #
    def t_whoami(self, _a: dict) -> dict:
        h = self.hive_view()
        cfg = h.agent(self.agent)
        rows = self._rows(h)
        mine = [r for r in rows if self.agent in (r["owner"], r["claim_agent"])]
        claimable = []
        for tid, c in h.cards().items():
            if c.get("state") != "ready" or c.get("owner"):
                continue
            if c.get("state") in HANDOFF_STATES:
                continue  # blocked / conflict / needs_review / shelved 不是「能领」
            if h.result_info(tid) or h.claim_info(tid):
                continue
            good, _ = self._can_do(cfg, c, h)
            if good:
                claimable.append(tid)
        todo: dict = {}
        if self.is_controller:
            # 总控视角：今天该干什么
            todo = {
                "to_land": h.landable(),
                "conflict": [t for t, c in h.cards().items()
                             if c.get("state") == "conflict"],
                "blocked": [t for t, c in h.cards().items()
                            if c.get("state") == "blocked"],
                "needs_review": [t for t, c in h.cards().items()
                                 if c.get("state") == "needs_review"],
                "ready": [t for t, c in h.cards().items()
                          if c.get("state") == "ready" and not c.get("owner")],
                # 搁置不计入上面任何「今天该干什么」的口径（不算挂账），
                # 但单列一份，免得封着封着就忘了。
                "shelved": [t for t, c in h.cards().items()
                            if c.get("state") == SHELVED_STATE],
            }
        return ok(
            f"我是 {self.agent}（{cfg.get('mode') or 'exec'} 模式）",
            agent=self.agent,
            role=self.role,
            mode=cfg.get("mode") or ("manual" if cfg.get("manual") else "exec"),
            capabilities=cfg.get("capabilities") or [],
            abilities=cfg.get("abilities") or [],
            repos=cfg.get("repos") or {},
            worktrees=str(worktree_root(self.agent, cfg, state_root(self.agent))),
            max_concurrency=cfg.get("max_concurrency") or 1,
            host=cfg.get("host") or "",
            hive_dir=str(self.hive_dir),
            mine=mine,
            claimable=sorted(claimable),
            **({"todo": todo} if self.is_controller else {}),
        )

    def t_list_tasks(self, a: dict) -> dict:
        h = self.hive_view()
        state = (a.get("state") or "").strip()
        repo = (a.get("repo") or "").strip()
        mine_only = bool(a.get("mine_only"))
        limit = int(a.get("limit") or 50)
        rows = self._rows(h)
        if state:
            rows = [r for r in rows if r["state"] == state]
        if repo:
            rows = [r for r in rows if r["repo"] == repo]
        if mine_only:
            rows = [r for r in rows if self.agent in (r["owner"], r["claim_agent"])]
        rows = rows[:limit]
        return ok(f"{len(rows)} 张卡", tasks=rows)

    def t_get_task(self, a: dict) -> dict:
        tid = a["task_id"]
        h = self.hive_view()
        card = h.card(tid)
        body = card.pop("_body", "")
        card.pop("_path", None)
        res = h.result_info(tid)
        claim = h.claim_info(tid)
        extra: dict = {}
        # 异步提交的 phase 只在 owner 机器上有 job 文件；别机看到的是
        # submit_remote=True，不假装自己知道进度（T-0492）。
        job = submit_job_status(self.agent, tid, has_result=bool(res))
        if job:
            extra["submit"] = {
                "phase": job.get("phase") or "",
                "pid": job.get("pid") or 0,
                "verify_index": job.get("verify_index") or 0,
                "verify_total": job.get("verify_total") or 0,
                "updated": job.get("updated") or "",
                "log": job.get("log") or "",
                "log_tail": submit_job_tail(self.agent, tid),
                "error": job.get("error") or "",
            }
        elif isinstance(claim, dict) and claim.get("agent") \
                and claim.get("agent") != self.agent:
            extra["submit_remote"] = True
        return ok(f"{tid}：{card.get('title')}",
                  card=card,
                  task_md=body.strip(),
                  claim=claim,
                  result=res,
                  **extra)

    def t_list_pending(self, a: dict) -> dict:
        """列出可领的卡（只读，不 claim）。

        两条路径：
          - **不给 `agent`**：返回全部 `ready` 且无人持有的卡，按任务号排序，
            不评分（score=None、reasons=[]）——只回答「现在有哪些卡等着被领」。
          - **给了 `agent`**：用 `pending_matcher.match_tasks_for_agent` 按能力/仓库/
            依赖打分排序，每条带 `score` / `reasons`；`agent` 未登记报错文本（不抛栈）。
        返回结构与 `hive_list_tasks` 一致：`{"tasks": [...], "count": n}`。
        """
        if pm is None:
            return err("缺少 pending_matcher.py：把它拷到 hive.py 同目录再试",
                       hint="用 hive_list_tasks 看全貌")
        h = self.hive_view()
        cards = h.cards()
        agent_name = (a.get("agent") or "").strip()
        limit_raw = a.get("limit")
        limit = max(0, int(limit_raw) if limit_raw not in (None, "") else 20)

        def _row(tid: str, card: dict, score: int | None,
                 reasons: list[str]) -> dict:
            return {
                "id": tid,
                "title": card.get("title") or "",
                "state": card.get("state") or "",
                "owner": card.get("owner") or "",
                "repo": card.get("repo") or "",
                "priority": card.get("priority") or "",
                "paths": card.get("paths") or [],
                "verify": card.get("verify") or [],
                "depends_on": card.get("depends_on") or [],
                "score": score,
                "reasons": reasons,
            }

        # ready 且无人持有的候选池（两条路径共同的前提）
        pending = [(tid, c) for tid, c in sorted(cards.items())
                   if c.get("state") == "ready"
                   and not str(c.get("owner") or "").strip()]

        if not agent_name:
            tasks = [_row(tid, c, None, []) for tid, c in pending]
            tasks = tasks[:limit]
            return ok(f"当前 {len(tasks)} 张卡可领", tasks=tasks, count=len(tasks))

        if not h.agents().get(agent_name):
            return err(f"没有登记 agent {agent_name}",
                       hint=f"hive agent list 看看有哪些（当前请求的是 {agent_name!r}）")

        cfg = h.agent(agent_name)
        matched = pm.match_tasks_for_agent(cards, cfg, limit=None)
        # 匹配模块已判 ready/owner，这里再兜一层防御
        matched = [m for m in matched
                   if m["task"].get("state") == "ready"
                   and not str(m["task"].get("owner") or "").strip()]
        tasks: list[dict] = []
        for m in matched:
            tid = str(m["task"].get("id") or "").strip()
            if not tid:
                continue
            tasks.append(_row(tid, m["task"], m["score"], m["reasons"]))
        # 兜底排序：同分按任务号升序（匹配模块已排，这里保证输出稳定）
        tasks.sort(key=lambda t: (-(t["score"] or 0), t["id"]))
        tasks = tasks[:limit]
        return ok(f"{agent_name} 可领 {len(tasks)} 张卡", tasks=tasks, count=len(tasks))

    def t_next(self, _a: dict) -> dict:
        h = self.hive_view()
        cfg = h.agent(self.agent)
        accept_mode = (cfg.get("mode") or
                       ("manual" if cfg.get("manual") else "exec")) == "accept"
        for tid, c in sorted(h.cards().items(),
                             key=lambda kv: (PRIORITY_ORDER.get(kv[1].get("priority"), 9), kv[0])):
            if accept_mode:
                # 派单—接单：只接派给我的单，不抢无主单，也不碰别人的单。
                # 派单被 watchdog 退回 ready 后仍保留 dispatched_to，照样能接。
                target = str(c.get("dispatched_to") or c.get("owner") or "").strip()
                if target != self.agent:
                    continue
                if c.get("state") not in ("ready", "assigned"):
                    continue
                if c.get("owner") and c.get("owner") != self.agent:
                    continue
            else:
                if c.get("state") != "ready" or c.get("owner"):
                    continue
            if c.get("state") in HANDOFF_STATES:
                continue  # blocked / conflict / needs_review / shelved 不是「能领」
            if h.result_info(tid) or h.claim_info(tid):
                continue
            good, why = self._can_do(cfg, c, h)
            if good:
                nxt = ("hive_accept" if accept_mode else "hive_claim")
                return ok(f"建议接 {tid}：{c.get('title')}",
                          task_id=tid, title=c.get("title"), repo=c.get("repo"),
                          priority=c.get("priority"), paths=c.get("paths") or [],
                          verify=c.get("verify") or [],
                          hint=f"下一步调用 {nxt}(task_id=\"{tid}\")")
        msg = ("现在没有派给我的待接单卡" if accept_mode else
               "现在没有我能接的卡（都已被领走、依赖未就绪，或我的能力/仓库不匹配）")
        return err(msg, hint="用 hive_list_tasks 看看全貌，或 hive_stats 看整体进度")

    def t_accept(self, a: dict) -> dict:
        """接单：只领派给我自己的卡（accept 模式）。"""
        tid = a["task_id"]
        h = self.hive()
        try:
            h.cmd_accept(tid, self.agent)
        except HiveError as exc:
            return err(str(exc),
                       hint="用 hive_list_tasks 确认派单对象，或 hive_next 挑一张派给我的卡")
        return ok(f"{tid} 接单成功（{self.agent}）", task_id=tid,
                  hint="在 worktree 里干活并写 .hive/summary.md，完成后 hive_submit")

    def t_claim(self, a: dict) -> dict:
        tid = a["task_id"]
        h = self.hive()
        card = h.card(tid)
        if card.get("state") == SHELVED_STATE:
            return err(f"{tid} 已搁置，不会被派发；先 hive unshelve {tid} 取消搁置")
        if card.get("state") == "done" or h.result_info(tid):
            return err(f"{tid} 已经有结果或已关闭")

        # 顺序和 Hive.cmd_take 完全一致：**先抢 claim 锁，抢到才 assign**。
        # 旧顺序是先 `_assign_local` 写 owner/state 再 `w.claim` 抢锁 —— 但
        # `_assign_local` 只是改卡文件 + push main，本身不是原子抢锁。两个 agent
        # 同时 claim 同一张 ready 卡时，两边都可能通过开头的 claim_info 检查（此刻
        # 还没人有租约），然后都去改卡、push main；即便一方 w.claim 失败，卡也已经被
        # 写成「owner=A、租约却在 B 手上」的半 assigned 状态，watchdog / dispatch
        # 看到 owner 有主就不会再派，卡就卡死（T-0146 遗留风险，本卡收口）。
        claim_holder = _claim_holder(h.claim_info(tid))
        if claim_holder and claim_holder != self.agent:
            return err(f"{tid} 已被 {claim_holder} 领取")

        w = self.worker()
        if not claim_holder and not w.claim(
                tid, manual=True, force_deps=bool(a.get('force_deps', False))):
            # store 模式：按结构化原因分类，别把「leader 没这张卡」「集群不可用」
            # 一律翻译成「已被 别人 领取，抢不到」（缺卡误导性最强，会让人去
            # 找根本不存在的持有者，而卡其实还是 ready）。
            failure = getattr(w, "last_claim_error", None)
            if isinstance(failure, StoreCallError):
                msg = failure.describe(tid)
                hint = {
                    "no_task": "leader store 缺这张新卡；worker 已尝试自动补登记，"
                               "若仍失败请检查 leader 是否摄入了最新任务卡",
                    "taken": "用 hive_list_tasks / hive_whoami 看当前持有者",
                    "unavailable": "检查本机集群与 leader 是否在线（hive cluster status）",
                }.get(failure.kind, "看 hive doctor 输出定位")
                return err(msg, hint=hint)
            info = h.claim_info(tid)
            holder = _claim_holder(info) or "别人"
            return err(f"{tid} 已被 {holder} 领取，抢不到")

        # 锁到手之后才写 owner/state；抢锁失败时这里根本不会执行，
        # 所以不可能留下半 assigned 的卡。store 模式不再写 Git assign。
        if claim_backend() != "store":
            h._assign_local(tid, self.agent)
            h.commit_and_push(f"take {tid} -> {self.agent} (via mcp)")

        wt = self.worktree(w.cfg, tid)
        if not (wt / ".hive" / "task.md").exists():
            w.prepare(tid)

        # 有人在看板上给这张卡留过话：落一份到 worktree，并回给调用方。
        # 集群没起时 notes 为空，领卡照常（留言是增强，不是前置条件）。
        from hive import chat_notes_for_task, render_chat_notes
        notes = chat_notes_for_task(tid)
        chat_md = ""
        if notes:
            try:
                chat_md = str(wt / ".hive" / "chat.md")
                Path(chat_md).write_text(render_chat_notes(notes), encoding="utf-8")
            except OSError:
                chat_md = ""

        return ok(f"{tid} 已领取，worktree 备好",
                  task_id=tid,
                  worktree=str(wt),
                  task_md=str(wt / ".hive" / "task.md"),
                  summary_md=str(wt / ".hive" / "summary.md"),
                  chat_md=chat_md,
                  chat=notes,
                  branch=f"task/{tid}",
                  paths=card.get("paths") or [],
                  verify=card.get("verify") or [],
                  hint=("在 worktree 里改代码，把工作说明写进 summary.md，"
                        "然后调 hive_submit；干不下去就调 hive_abort 把卡还回去"
                        + ("。注意：这张卡有人留过话，先看 chat 字段/.hive/chat.md"
                           if notes else "")))

    def t_submit(self, a: dict) -> dict:
        tid = a["task_id"]
        h = self.hive()
        card = h.card(tid)
        if h.result_info(tid):
            return err(f"{tid} 已经有结果（要重跑先用 hive_retry / 让总控 retry）")
        owner = (card.get("owner")
                 or (h.claim_info(tid) or {}).get("agent") or "")
        if owner != self.agent:
            return err(f"{tid} 不归我（owner={owner or '无'}），只能提交自己的卡",
                       hint=f"先 hive_claim(task_id=\"{tid}\") 把它领过来")
        cfg = h.agent(owner)
        wt = self.worktree(cfg, tid)
        if not wt.exists():
            return err(f"worktree 不存在：{wt}", hint="先 hive_claim 领取")

        note = a.get("note") or ""
        if note and not (wt / ".hive" / "summary.md").exists():
            (wt / ".hive").mkdir(parents=True, exist_ok=True)
            (wt / ".hive" / "summary.md").write_text(note, encoding="utf-8")

        try:
            info = h.submit_async(tid, note=note, keep=True)
        except HiveError as exc:
            return err(f"{tid} 提交失败：{exc}",
                       hint="commit/push 失败时分支没推上去，改完再提交；"
                            "若只是后台起不来，看 job/log 或 hive_get_task")
        return ok(f"{tid} 已提交，verify 在后台跑",
                  task_id=tid, status="submitting",
                  phase=info.get("phase"),
                  branch=info.get("branch"),
                  head=info.get("head"),
                  job=info.get("job"),
                  log=info.get("log"),
                  pid=info.get("pid"),
                  verify_total=info.get("verify_total"),
                  existing=info.get("existing", False),
                  hint=("分支已推送；verify 结果稍后落 res/<tid>，"
                        "用 hive_get_task / hive_result 查 phase，不要重复 submit"))

    def t_block(self, a: dict) -> dict:
        tid = a["task_id"]
        reason = (a.get("reason") or "").strip() or "未说明"
        h = self.hive()
        card = h.card(tid)
        owner = card.get("owner") or ""
        if owner and owner != self.agent:
            return err(f"{tid} 归 {owner}，不能替别人挂起",
                       hint="只能操作自己名下的卡")
        try:
            h.cmd_block(tid, reason, who=self.agent)
        except HiveError as e:
            return err(str(e))
        return ok(f"{tid} 已挂起：{reason}", task_id=tid, state="blocked",
                  hint="环境就绪后用 hive_unblock 放回队列")

    def t_unblock(self, a: dict) -> dict:
        tid = a["task_id"]
        reason = (a.get("reason") or "").strip() or "已解除挂起"
        h = self.hive()
        try:
            h.cmd_unblock(tid, reason, who=self.agent)
        except HiveError as e:
            return err(str(e), hint="只有 blocked 的卡能解除挂起")
        st = self.hive().card(tid).get("state")
        return ok(f"{tid} 已解除挂起，回到 {st}", task_id=tid, state=st)

    def t_abort(self, a: dict) -> dict:
        tid = a["task_id"]
        reason = (a.get("reason") or "").strip() or "未说明"
        requeue = a.get("requeue")
        requeue = True if requeue is None else bool(requeue)
        h = self.hive()
        card = h.card(tid)
        if h.result_info(tid):
            return err(f"{tid} 已经有结果，不能终止（要重跑找总控 retry）")
        claim = h.claim_info(tid)
        owner = card.get("owner") or ""
        if claim and claim.get("agent") != self.agent:
            return err(f"{tid} 的租约在 {claim.get('agent')} 手上，不能替别人终止")
        if not claim and owner != self.agent:
            return err(f"{tid} 不归我（owner={owner or '无'}），没什么可终止的")

        if rev_parse(h.dir, f"origin/claim/{tid}"):
            git(["push", "origin", f":refs/heads/claim/{tid}"], h.dir, check=False)
        if requeue and owner == self.agent:
            card["owner"] = None
            card["state"] = "ready"
            h.save_card(card)
            h.commit_and_push(f"abort {tid} by {self.agent}: {reason}")
        return ok(f"{tid} 已终止（{'退回 ready 重新排队' if requeue else '保留归属，仅释放租约'}）",
                  task_id=tid, requeued=requeue and owner == self.agent, reason=reason)

    def t_extend_lease(self, a: dict) -> dict:
        tid = a["task_id"]
        minutes = int(a.get("minutes") or 60)
        h = self.hive()
        claim = h.claim_info(tid)
        if not claim:
            return err(f"{tid} 当前没有租约，先 hive_claim")
        if claim.get("agent") != self.agent:
            return err(f"{tid} 的租约属于 {claim.get('agent')}，不能替别人续期")
        if h.result_info(tid):
            return err(f"{tid} 已经有结果，不需要续租")
        if claim_backend() == "store":
            # T-0387：store 后端的租约在 leader store 里，续租必须走 store_renew；
            # 只写 git 的 claim/<tid> 分支对看板和回收无效（它们读的都是 store）。
            # 语义与 git 分支一致：从原到期时间累加 minutes（store 的 renew 就是
            # max(now, lease_until) + minutes*60；已过期会被拒绝续租）。
            try:
                out = store_lease(tid, self.agent,
                                  str(claim.get("lease_id") or ""), minutes)
            except HiveError as e:
                return err(f"续租失败：{e}")
            new_until = lease_until_iso((out.get("claim") or {}).get("lease_until"))
            return ok(f"{tid} 租约加了 {minutes} 分钟，新的到期时间 {new_until}",
                      task_id=tid, lease_until=new_until, added_minutes=minutes)
        # 从「原到期时间」往后加，不是从现在：原租约 180 分钟、续 60 分钟，
        # 从现在算反而会把到期时间提前，等于没续
        until = parse_iso(claim["lease_until"]) if claim.get("lease_until") else now()
        if until < now():
            until = now()  # 已经过期的就按现在重新起算
        until = until + timedelta(minutes=minutes)
        payload = json.dumps({
            "task": tid, "agent": self.agent,
            "claimed_at": claim.get("claimed_at") or iso(),
            "lease_until": iso(until),
            "host": claim.get("host") or (os.uname().nodename if hasattr(os, "uname") else ""),
            "extended": True,
        }, ensure_ascii=False, indent=2)
        try:
            commit_file_to_ref(h.dir, f"claims/{tid}.json", payload, f"claim/{tid}",
                               "origin/main", f"extend lease {tid} +{minutes}m", force=True)
        except HiveError as e:
            return err(f"续租失败：{e}")
        return ok(f"{tid} 租约加了 {minutes} 分钟，新的到期时间 {iso(until)}",
                  task_id=tid, lease_until=iso(until), added_minutes=minutes)

    def t_progress(self, a: dict) -> dict:
        tid = a["task_id"]
        text = a.get("text") or ""
        h = self.hive()
        card = h.card(tid)
        cfg = h.agent(card.get("owner") or self.agent)
        wt = self.worktree(cfg, tid)
        if not wt.exists():
            return err(f"worktree 不存在：{wt}", hint="先 hive_claim 领取")
        (wt / ".hive").mkdir(parents=True, exist_ok=True)
        p = wt / ".hive" / "progress.md"
        with p.open("a", encoding="utf-8") as f:
            f.write(f"\n## {iso()}\n\n{text.strip()}\n")
        return ok(f"{tid} 进度已记录", path=str(p))

    def t_result(self, a: dict) -> dict:
        tid = a["task_id"]
        res = self.hive_view().result_info(tid)
        if not res and self.cache is not None:
            # 缓存最多落后一个刷新周期；刚 submit 完立刻查结果时兜底读一次真仓。
            res = self.hive().result_info(tid)
        job = submit_job_status(self.agent, tid, has_result=bool(res))
        if not res:
            if job:
                return ok(f"{tid} 还在后台 verify：{job.get('phase')}",
                          task_id=tid, status="submitting", result=None,
                          submit={"phase": job.get("phase"),
                                  "verify_index": job.get("verify_index") or 0,
                                  "verify_total": job.get("verify_total") or 0,
                                  "log_tail": submit_job_tail(self.agent, tid)},
                          hint="等 job 写完结果再查；phase=lost 就 hive_retry 重来")
            return err(f"{tid} 还没有结果")
        v = _verify_verdict(res.get("verify") or [])
        res["verify_strength"] = v["verdict"]
        res["verify_entries"] = v["verify"]
        note = ("只有弱验收（grep/test -f 之类），成果没被真正执行验证"
                if v["verdict"] == "weak-pass" else "")
        extra = {}
        if job:
            extra["submit"] = {"phase": job.get("phase"),
                               "log_tail": submit_job_tail(self.agent, tid)}
        return ok(f"{tid}：{res.get('status')}"
                  + (f"（{note}）" if note else ""),
                  result=res, verify_strength=v["verdict"], **extra)

    def t_stats(self, _a: dict) -> dict:
        h = self.hive_view()
        rows = self._rows(h)
        done = [r for r in rows if r["result"] == "done"]
        failed = [r for r in rows if r["result"] == "failed"]
        running = [r for r in rows if r["state"] == "running"]
        ready = [r for r in rows if r["state"] == "ready" and not r["owner"]]
        durs = sorted(r["duration_s"] for r in done if r["duration_s"])
        total = len(done) + len(failed)
        return ok(f"共 {len(rows)} 张卡，完成 {len(done)}，失败 {len(failed)}，进行中 {len(running)}",
                  tasks=len(rows), done=len(done), failed=len(failed),
                  running=len(running), ready=len(ready),
                  merge=sum(1 for r in rows if r["result"] == "done" and r["state"] != "done"),
                  pass_rate=round(len(done) / total * 100, 1) if total else 0.0,
                  median_s=durs[len(durs) // 2] if durs else 0,
                  mine=[r["id"] for r in rows if self.agent in (r["owner"], r["claim_agent"])])

    # -- 总控专属工具 ------------------------------------------------------ #
    def _need_controller(self):
        if not self.is_controller:
            return err(
                "这个工具只有总控角色能用",
                hint="以 --role controller 启动 MCP server（见 docs/MCP接入.md）")
        return None

    def t_land(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        tid = a.get("task_id") or ""
        apply = bool(a.get("apply"))
        if not tid and not a.get("all"):
            return err("要么给 task_id，要么 all=true")
        h = self.hive()
        try:
            out = h.cmd_land(tid=tid or None, apply=apply, note=a.get("note") or "",
                             all_tasks=bool(a.get("all")),
                             remote=(a.get("remote") or None))
        except HiveError as e:
            return err(str(e))
        plans = out if isinstance(out, list) else [out]
        bad = [p for p in plans if p.get("problems") or p.get("conflicts")]
        if bad:
            conflicts = [c for p in bad for c in (p.get("conflicts") or [])]
            # 措辞必须和实际 apply 一致：传了 apply=true 却回「默认只预演」会误导总控
            # （LLM 总控靠读这条 message 判断自己处在什么模式）
            msg = ("合入冲突：已传 apply=true，也未改动任何东西"
                   "（绝不自动解冲突、绝不 force push）" if apply
                   else "合入没成功（默认只预演，什么都没动）")
            return err(msg, plans=bad, conflicts=sorted(set(conflicts)),
                       applied=apply,
                       hint="看 conflicts 字段；解冲突后重试，或让人工处理")
        return ok("预演通过，加 apply=true 真的合入" if not apply
                  else f"已合入并关闭 {len(plans)} 张卡",
                  plans=plans, applied=apply)

    def t_close(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        h = self.hive()
        try:
            h.cmd_close(a["task_id"], a.get("note") or "")
        except HiveError as e:
            return err(str(e))
        return ok(f"{a['task_id']} 已关闭（结果已归档，claim/res 分支已删）",
                  task_id=a["task_id"])

    def t_retry(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        h = self.hive()
        try:
            h.cmd_retry(a["task_id"], a.get("agent") or None,
                        fresh=bool(a.get("fresh")))
        except HiveError as e:
            return err(str(e))
        return ok(f"{a['task_id']} 已重新入队",
                  task_id=a["task_id"],
                  hint="结果和租约都清了；确认这是你想要的再继续")

    def t_assign(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        h = self.hive()
        try:
            h.cmd_assign(a["task_id"], a["agent"])
        except HiveError as e:
            return err(str(e))
        return ok(f"{a['task_id']} 已指派给 {a['agent']}",
                  task_id=a["task_id"], agent=a["agent"])

    def t_dispatch(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        h = self.hive()
        try:
            h.cmd_dispatch(apply=bool(a.get("apply")), limit=a.get("limit"),
                           only_agent=a.get("agent"))
        except HiveError as e:
            return err(str(e))
        return ok("分派完成" if a.get("apply") else "这是分派计划（dry-run）",
                  applied=bool(a.get("apply")),
                  hint="看上面的输出；确认后传 apply=true")

    def t_gc(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        h = self.hive()
        try:
            h.cmd_gc(int(a.get("minutes") or 180))
        except HiveError as e:
            return err(str(e))
        return ok("过期租约回收完成", applied=bool(a.get("apply")))

    def t_watchdog(self, a: dict) -> dict:
        deny = self._need_controller()
        if deny:
            return deny
        h = self.hive()
        try:
            n = h.cmd_watchdog(minutes=int(a.get("minutes") or 0),
                               apply=bool(a.get("apply")),
                               orphan_grace=int(a.get("orphan_grace") or 30))
        except HiveError as e:
            return err(str(e))
        return ok("看门狗检查完成",
                  reclaimed=n, applied=bool(a.get("apply")))

    def t_doctor(self, _a: dict) -> dict:
        h = self.hive_view()
        issues: list[str] = []
        cards = h.cards()
        for tid, c in cards.items():
            if not c.get("repo"):
                issues.append(f"{tid}: 没填 repo")
            if not c.get("verify") and c.get("state") != "done":
                issues.append(f"{tid}: 没有 verify 命令（验收机没法接）")
            for d in (c.get("depends_on") or []):
                if d not in cards:
                    issues.append(f"{tid}: 依赖了不存在的卡 {d}")
            claim = h.claim_info(tid)
            res = h.result_info(tid)
            if claim and res and tid not in [r for r in cards if cards[r].get("state") == "done"]:
                issues.append(f"{tid}: 有结果但没 close（待合入）")
            if claim and not res and parse_iso(claim.get("lease_until") or iso()) < now():
                issues.append(f"{tid}: 租约已过期（{claim.get('agent')}），该 gc 回收")
        for name in h.agents():
            cfg = h.agent(name)
            if not (cfg.get("repos") or {}):
                issues.append(f"agent {name}: 没登记任何仓库")
        return ok("体检完成" + (f"，{len(issues)} 个问题" if issues else "，没发现问题"),
                  issues=issues, healthy=not issues)

    # ---- 跨机留言 ----
    #
    # 不走 git：MCP 的独占 clone 每轮 reset --hard，写进仓里的东西会被冲掉；
    # 留言统一走本机集群的 HTTP（127.0.0.1:<cluster port>），由集群同步到全网。
    def t_chat_post(self, a: dict) -> dict:
        from hive import chat_cluster_post, chat_scope_or_raise
        text = str(a.get("text") or "").strip()
        if not text:
            return err("text 不能为空")
        try:
            scope = chat_scope_or_raise(str(a.get("scope") or ""),
                                        str(a.get("task_id") or ""),
                                        str(a.get("to_agent") or ""))
        except HiveError as e:
            return err(str(e))
        kind = str(a.get("kind") or "note")
        if kind not in ("note", "question", "answer"):
            kind = "note"
        code, data = chat_cluster_post(text, scope, kind, self.agent)
        if code != 200 or not isinstance(data, dict) or not data.get("ok"):
            detail = (data or {}).get("error") if isinstance(data, dict) else ""
            return err(f"发不出去：{detail or ('HTTP %s' % code)}"
                       "（本机集群没起？hive cluster serve）")
        msg = data.get("message") or {}
        return ok(f"已发到 {scope}", scope=scope, sent=msg)

    def t_chat_read(self, a: dict) -> dict:
        from hive import chat_cluster_list, chat_seen_get, chat_seen_set
        scope_arg = str(a.get("scope") or "").strip()
        task = str(a.get("task_id") or "").strip()
        if task:
            scope_arg = "task:" + task
        try:
            limit = max(1, min(int(a.get("limit") or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        if scope_arg:
            scopes = [scope_arg]
        else:
            # 默认「跟我有关的」：大厅 + 私信 + 我名下各卡
            scopes = ["hall", f"agent:{self.agent}"]
            try:
                cards = self.hive_view().cards()
                for tid, c in cards.items():
                    if c.get("owner") == self.agent or c.get("claim_agent") == self.agent:
                        scopes.append("task:" + tid)
            except Exception:  # noqa: BLE001  卡读不出来也要能读大厅
                pass
        code, data = chat_cluster_list(0.0, "", 300)
        if code != 200 or not isinstance(data, dict):
            return err("读不到留言：本机集群没起（hive cluster serve）")
        msgs = [m for m in (data.get("messages") or [])
                if str(m.get("scope") or "") in scopes]
        try:
            since = float(a.get("since_epoch") or 0)
        except (TypeError, ValueError):
            since = 0.0
        if since > 0:
            msgs = [m for m in msgs if float(m.get("epoch") or 0) > since]
        if a.get("unread_only"):
            msgs = [m for m in msgs
                    if float(m.get("epoch") or 0) > chat_seen_get(str(m.get("scope") or "hall"))]
        if a.get("mark_read", True) and msgs:
            newest: dict[str, float] = {}
            for m in msgs:
                s = str(m.get("scope") or "hall")
                newest[s] = max(newest.get(s, 0.0), float(m.get("epoch") or 0))
            for s, e in newest.items():
                chat_seen_set(s, e)
        msgs = msgs[-limit:]
        if not msgs:
            return ok("没有新留言", messages=[], scopes=scopes)
        lines = []
        for m in msgs:
            lines.append("[%s] %s: %s" % (
                m.get("scope"), m.get("from") or "匿名", m.get("text") or ""))
        return ok("\n".join(lines), messages=msgs, scopes=scopes,
                  epoch=max(float(m.get("epoch") or 0) for m in msgs))

    HANDLERS = {
        "hive_whoami": t_whoami,
        "hive_list_tasks": t_list_tasks,
        "hive_get_task": t_get_task,
        "hive_next": t_next,
        "hive_list_pending": t_list_pending,
        "hive_claim": t_claim,
        "hive_accept": t_accept,
        "hive_submit": t_submit,
        "hive_block": t_block,
        "hive_unblock": t_unblock,
        "hive_abort": t_abort,
        "hive_extend_lease": t_extend_lease,
        "hive_progress": t_progress,
        "hive_result": t_result,
        "hive_stats": t_stats,
        "hive_land": t_land,
        "hive_close": t_close,
        "hive_retry": t_retry,
        "hive_assign": t_assign,
        "hive_dispatch": t_dispatch,
        "hive_gc": t_gc,
        "hive_watchdog": t_watchdog,
        "hive_doctor": t_doctor,
        "hive_chat_post": t_chat_post,
        "hive_chat_read": t_chat_read,
    }


# --------------------------------------------------------------------------- #
# MCP stdio 传输层（JSON-RPC 2.0）
# --------------------------------------------------------------------------- #

class McpServer:
    def __init__(self, impl: HiveMcp, protocol_version: str = PROTOCOL_VERSION):
        self.impl = impl
        self.protocol_version = protocol_version

    def result(self, rid, payload: dict) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "result": payload}

    def error(self, rid, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": code, "message": message}}

    def _instructions(self) -> str:
        who = (f"总控 agent {self.impl.agent}" if self.impl.is_controller
               else f"执行 agent {self.impl.agent}")
        if self.impl.is_controller:
            return (
                f"hive 任务总线。你是{who}，**你的操作会改动 main 分支**。"
                "典型流程：hive_whoami 看今天该干什么 → hive_dispatch 分派（默认 dry-run）"
                " → hive_land 合入已完成的卡（默认 dry-run，传 apply=true 才真推）。"
                "**破坏性操作一律先不传 apply 看计划**；冲突时 hive_land 会返回 error 和"
                "冲突文件清单，绝不自动解冲突、绝不 force push。"
                "hive_retry 会清掉结果和归档，对已 close 的卡尤其要谨慎。"
            )
        return (
            f"hive 任务总线。你的身份是{who}。"
            "典型流程：hive_whoami 看自己 → hive_next 挑卡 → hive_claim 领取 → "
            "在返回的 worktree 里干活并写 .hive/summary.md → hive_submit 提交 → "
            "hive_result 看验收结果。干不下去就 hive_abort 把卡还回去，别干耗到租约过期。"
            "派单—接单（accept）模式的 agent 改用 hive_accept 接单：只领派给自己的卡，"
            "不抢无主单或别人的单。"
            "另外：领卡后用 hive_chat_read 看一眼这张卡有没有人留言（可能是人的指点）；"
            "对任务有疑问、或要提醒别的 agent 某个坑，用 hive_chat_post 留言——"
            "它走集群，别的机器和看板 1~2 秒内就能看到，比闷头猜强。"
        )

    def handle(self, msg: dict):
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = (requested if requested in ("2025-03-26", "2024-11-05")
                       else self.protocol_version)
            return self.result(rid, {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
                "instructions": (
                    self._instructions()
                ),
            })
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "ping":
            return self.result(rid, {})
        if method == "tools/list":
            tools = [t for t in TOOLS
                     if self.impl.is_controller
                     or t["name"] not in CONTROLLER_TOOLS]
            return self.result(rid, {"tools": tools})
        if method == "resources/list":
            return self.result(rid, {"resources": []})
        if method == "prompts/list":
            return self.result(rid, {"prompts": []})
        if method == "tools/call":
            return self._call_tool(rid, params)
        if rid is None:
            return None
        return self.error(rid, -32601, f"不支持的方法：{method}")

    def _call_tool(self, rid, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        handler = HiveMcp.HANDLERS.get(name)
        if handler is None:
            return self.error(rid, -32602, f"没有工具 {name}")
        try:
            # stdout 被协议独占：底层 hive 代码里有 print（比如 cmd_submit 的提交回执），
            # 不接住就直接把 JSON-RPC 流搅坏了。统一赶到 stderr。
            with _redirect_stdout(sys.stderr):
                envelope = handler(self.impl, args)
        except HiveError as e:
            envelope = err(str(e))
        except Exception as e:  # 兜底：MCP 客户端不该看到裸 traceback
            envelope = err(f"{type(e).__name__}: {e}")
        text = json.dumps(envelope, ensure_ascii=False, indent=2)
        return self.result(rid, {
            "content": [{"type": "text", "text": text}],
            "isError": envelope.get("status") == "error",
        })


def sync_ttl() -> float:
    """MCP 每次工具调用前要不要重新 fetch + reset。

    默认 10 秒：连续调用不必每次都等一次网络往返（实测远端慢时 fetch 要 30~60s，
    客户端会把「长时间没响应」当成死锁/超时）。设 0 回到「每次都拉」的旧行为
    —— 最实时，但每次工具调用都要付一次网络往返。
    """
    raw = (os.environ.get("HIVE_MCP_SYNC_TTL") or "").strip()
    if not raw:
        return 10.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 10.0


def force_utf8() -> None:
    """把 stdout/stderr 强制成 UTF-8。

    Windows 控制台默认是 cp936/GBK：任何非 ASCII 经 print 写出都会被编成 GBK 字节，
    MCP 客户端按 UTF-8 读就成了乱码（实测表现为记忆里中文全变成 `?`）。
    协议报文另有 ensure_ascii=True 兜底，这里是第二道保险。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def serve(impl: HiveMcp) -> int:
    server = McpServer(impl)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            print(json.dumps(server.error(None, -32700, f"JSON 解析失败：{e}")), flush=True)
            continue
        resp = server.handle(msg if isinstance(msg, dict) else {})
        if resp is not None:
            # ensure_ascii=True：报文保持纯 ASCII，彻底不受本地控制台编码影响
            print(json.dumps(resp, ensure_ascii=True), flush=True)
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def resolve_dir(agent: str, given: str | None) -> Path:
    """MCP server 必须用独占 clone：worker 初始化会 reset --hard origin/main。"""
    if given:
        return Path(given).expanduser().resolve()
    return (DEFAULT_STATE / "clones" / f"mcp-{agent}").expanduser().resolve()


def ensure_clone(src: Path, dst: Path) -> None:
    """从源仓的 origin URL 建独占 clone。

    不能直接 `git clone <本地路径>`：那样 origin 指向别人的工作区，push main 会被
    `receive.denyCurrentBranch` 拒掉。必须克隆真正的远端（Gitea）。
    """
    if (dst / ".git").exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    from hive import git as _git
    url = ""
    if (src / ".git").exists():
        try:
            url = _git(["remote", "get-url", "origin"], src).stdout.strip()
        except Exception:
            url = ""
    _git(["clone", "--quiet", url or str(src), str(dst)], Path(dst.parent))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="hive MCP server（stdio，零第三方依赖）")
    p.add_argument("--agent", default=os.environ.get("HIVE_AGENT", ""),
                   help="以哪个 agent 的身份运行（默认取 HIVE_AGENT）")
    p.add_argument("--role", default=os.environ.get("HIVE_ROLE", "worker"),
                   choices=["worker", "controller"],
                   help="worker=只能操作自己的卡（默认）；controller=总控，"
                        "多出 land/close/retry/assign/dispatch/gc，会改动 main")
    p.add_argument("--dir", default=os.environ.get("HIVE_DIR", ""),
                   help="协调仓库路径；不给就用 ~/.hive/clones/mcp-<agent>")
    p.add_argument("--source", default=None,
                   help="自动建 clone 时从哪拷（默认同目录下的 hive 仓）")
    args = p.parse_args(argv)

    force_utf8()   # Windows 默认 cp936 会把中文写成 GBK，客户端按 UTF-8 读就乱码

    if not args.agent:
        print("hive mcp: 必须指定 --agent（或设 HIVE_AGENT）——server 以某个 agent 的身份运行",
              file=sys.stderr)
        return 2

    dst = resolve_dir(args.agent, args.dir or None)
    src = Path(args.source).expanduser().resolve() if args.source else None
    if not (dst / ".git").exists():
        if src is None:
            # 默认从本文件所在仓（通常就是 hive 工具仓）拷
            src = Path(__file__).resolve().parent
        try:
            ensure_clone(src, dst)
        except Exception as e:
            print(f"hive mcp: 准备 clone 失败：{e}\n"
                  f"  手动来一次：git clone <hive 仓> {dst}", file=sys.stderr)
            return 2

    try:
        # 先 fetch + reset 再查：卡片/agent 都存在工作区文件里，光 fetch 不会更新它
        # （Worker.__init__ 每次也是这么干的，MCP 的每次工具调用同样如此）
        probe = Hive(dst)
        # 启动握手阶段默认不做 fetch/reset：远端引用多时 git fetch 实测 40s+，
        # reset --hard 在 ZFS/linuxulator 上也会耗 20s+，会把 MCP initialize
        # 拖过客户端 30s 超时（2026-12-29 fb98 小浣熊会话创建失败）。
        # 握手先用本地已有引用响应，首次工具调用时再按同步 TTL 增量同步。
        # 本地 clone 里查不到 agent（例如刚登记、clone 还是旧的）时补一次
        # fetch+reset 再判，避免懒同步把新 agent 误判成未登记。
        # 设 HIVE_MCP_LAZY_FETCH=0 可恢复启动即 fetch/reset 的旧行为。
        lazy = os.environ.get("HIVE_MCP_LAZY_FETCH", "1") != "0"
        if lazy:
            print("hive mcp: 启动阶段跳过 fetch/reset（HIVE_MCP_LAZY_FETCH=0 可恢复）",
                  file=sys.stderr)
            try:
                probe.agent(args.agent)
            except HiveError:
                lazy = False
        if not lazy:
            probe.fetch()
            git(["reset", "--hard", "-q", "origin/main"], dst)
            probe.agent(args.agent)  # 早失败：agent 没登记就直接退出
        impl = HiveMcp(dst, args.agent, role=args.role)
    except HiveError as e:
        print(f"hive mcp: {e}", file=sys.stderr)
        return 2

    print(f"hive mcp: agent={args.agent} role={args.role} dir={dst}",
          file=sys.stderr, flush=True)
    return serve(impl)


if __name__ == "__main__":
    sys.exit(main())

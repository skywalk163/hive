#!/usr/bin/env python3
"""P1：hived 的只读缓存。

`hived` 用一个**独立的 read clone** 周期性 fetch/reset，把任务卡、agent、claim、
result 解析成内存快照；MCP 读工具直接读快照，不发 git 子进程、不碰网络。
写工具仍然走 `HiveMcp.hive()`（独立 write clone），claim 语义不变。

缓存是**只读视图**，不是真相：WAIT 1~2 秒内的可见性由刷新周期决定。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from hive import (FETCH_ALWAYS_ENV, Hive, HiveError, IN_FLIGHT_STATES,
                  PRIORITY_ORDER, claim_backend, existing_ref_tids, git,
                  git_net, lease_until_iso, local_store, now,
                  overlay_store_state, parse_iso, read_ref_files_batch,
                  remote_head, rev_parse, status_prime_specs)

# 只缓存「在飞」卡的 claim/result；已 close 的卡从 main 的 results/ 文件读。
_CACHE_STATES = set(IN_FLIGHT_STATES) | {"assigned", "running", "submitted"}

# 刷新周期可环境变量覆盖（T-1060 规模止血）：
# 实测 500+ 卡 + 13 个 clone 时，单次 refresh 需要 git fetch+reset ~13s +
# 解析 517 卡 ~16s ≈ 29s；旧默认 2s 让后台线程永远满负荷，且末尾批量换
# 快照时持锁，把 whoami 拖到 200ms~1s。调大周期后 CPU 占用降到 1/5，
# 可见性延迟对人工派单无感。显式构造参数仍优先于环境变量。
INTERVAL_ENV = "HIVE_MCP_CACHE_INTERVAL"
GIT_INTERVAL_ENV = "HIVE_MCP_CACHE_GIT_INTERVAL"
# T-1062：remote_head 探测的进程内 TTL（秒）。与 refresh interval 协调：
# 至少覆盖 2 个刷新周期，空闲 tick 里绝大多数直接复用上次结论，不打网络。
REMOTE_TTL_ENV = "HIVE_MCP_CACHE_REMOTE_TTL"
REMOTE_TTL_DEFAULT_S = 10.0
# main 上真正影响只读快照的目录（白名单）：只有这些路径变了才需要全量解析。
_RELEVANT_PATHS = ("tasks", "results", "agents")


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def build_task_rows(cards: dict, claims: dict, results: dict,
                    display_state) -> list[dict]:
    """把快照推导成 MCP 视图行（`HiveMcp._rows()` 的**唯一**实现，T-1060）。

    ``cards`` / ``claims`` / ``results`` 都是 ``{tid: dict}`` 快照；
    ``display_state`` 传 ``Hive.display_state``（绑定方法或未绑定函数皆可），
    保证与 CLI ``status`` / ``task list`` 的显示态同源（T-0438），不另写一套。
    输出字段与改造前 ``HiveMcp._rows`` 逐字段一致，按 (priority, id) 排序。
    """
    rows = []
    for tid, c in cards.items():
        claim = claims.get(tid) or {}
        res = results.get(tid) or {}
        state = display_state(c, claim, res)
        lease_until = claim.get("lease_until")
        rows.append({
            "id": tid,
            "state": state,
            "owner": c.get("owner") or "",
            "claim_agent": claim.get("agent") or "",
            "lease_until": lease_until or "",
            "stale": bool(lease_until and not res
                          and parse_iso(lease_until) < now()),
            "repo": c.get("repo") or "",
            "priority": c.get("priority") or "",
            "needs": c.get("needs") or [],
            "title": c.get("title") or "",
            "result": res.get("status") or "",
            "duration_s": res.get("duration_s") or 0,
            "depends_on": c.get("depends_on") or [],
        })
    rows.sort(key=lambda r: (PRIORITY_ORDER.get(r["priority"], 9), r["id"]))
    return rows


class StoreSnapshot:
    """内存里的 store 只读快照（T-1061 卡号 T-1066）。

    接口与 ``hive_store.Store`` 的读方法同名（task / claim_info / result_info），
    所以 ``hive.overlay_store_state(card, snap)`` 可以原样复用 —— **不另写一套**
    overlay 规则（T-0438：无有效租约不得覆盖 Git 卡面，这条规则只有一份实现）。
    refresh 的 store 分支一次只读事务取回全表后，后续全是 O(1) 字典查找，
    不再逐卡往返 SQLite。
    """

    def __init__(self, tasks: dict | None = None, claims: dict | None = None,
                 results: dict | None = None):
        self.tasks = tasks or {}
        self.claims = claims or {}
        self.results = results or {}

    def task(self, tid: str) -> dict | None:
        return self.tasks.get(str(tid))

    def claim_info(self, tid: str) -> dict | None:
        return self.claims.get(str(tid))

    def result_info(self, tid: str) -> dict | None:
        return self.results.get(str(tid))

    def __len__(self) -> int:
        return len(self.tasks)


class ReadCache:
    def __init__(self, hive_dir: str | Path, interval: float | None = None,
                 git_interval: float | None = None,
                 remote_ttl: float | None = None):
        self.dir = Path(hive_dir).expanduser().resolve()
        interval = _env_float(INTERVAL_ENV, 2.0) if interval is None else interval
        git_interval = (_env_float(GIT_INTERVAL_ENV, 10.0)
                        if git_interval is None else git_interval)
        self.interval = max(0.5, float(interval))
        self.git_interval = max(self.interval, float(git_interval))
        remote_ttl = (_env_float(REMOTE_TTL_ENV, REMOTE_TTL_DEFAULT_S)
                      if remote_ttl is None else float(remote_ttl))
        # TTL 与刷新周期协调：至少 2 个 tick（空闲时不是每轮都打网络）；
        # 显式传 0 表示每次都探测（测试/排障用）。
        self.remote_ttl = (0.0 if remote_ttl <= 0
                           else max(remote_ttl, self.interval * 2.0))
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_git = 0.0
        self._updated_at = 0.0
        self._last_error = ""
        self._cards: dict[str, dict] = {}
        self._agents: dict[str, dict] = {}
        self._claims: dict[str, dict] = {}
        self._results: dict[str, dict] = {}
        self._statuses: dict[str, dict] = {}
        # 派生行缓存（T-1060）：refresh 末尾一次算好，读者只做浅拷贝。
        # 与 _cards/_claims/_results 同一把锁、同一次快照替换。
        self._rows: list[dict] = []
        self._row_index: dict[str, dict] = {}
        # store 快照 + 位点缓存（T-1061）：commit_seq 未前进时复用上一份内存
        # 快照，空闲 tick 不做任何表读取，只有一次 meta 位点查询。
        self._store_snapshot_cache: StoreSnapshot | None = None
        self._store_seq_cache: int | None = None
        self._store_key: str = ""
        # 上一次成功发布快照的 (Git HEAD, store 快照位点)：都未变时空闲 tick
        # 直接复用快照（T-1061）。只记「成功发布」的版本，失败/半截不记。
        self._snapshot_valid = False
        self._snapshot_head = ""
        self._snapshot_store_key: tuple[str, int] | None = None
        # T-1062：已应用快照对应的 origin/main SHA（= fetch/reset 后工作区 HEAD）
        # 与 remote_head 探测的进程内 TTL 缓存。
        self._head_sha = ""
        self._remote_probe_at = 0.0
        self._remote_probe_sha = ""

    # -- 生命周期 ---------------------------------------------------------- #
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="hive-mcp-cache",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def status(self) -> dict:
        with self._lock:
            return {
                "updated_at": self._updated_at,
                "cards": len(self._cards),
                "agents": len(self._agents),
                "claims": len(self._claims),
                "results": len(self._results),
                "rows": len(self._rows),
                "last_error": self._last_error,
            }

    def _loop(self) -> None:
        self.refresh()
        while not self._stop.wait(self.interval):
            try:
                self.refresh()
            except Exception as exc:  # noqa: BLE001  缓存失败不能拖垮 hived
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"

    # -- 刷新 -------------------------------------------------------------- #
    def _store_read(self, store):
        """返回可用于 overlay/claim/result 读取的 store 视图（T-1061）。

        新版 ``hive_store.Store``：先看位点缓存（commit_seq，与 cluster
        ``_store_seq()`` 同口径），位点未前进直接复用上一份 StoreSnapshot
        （**零表读取**）；位点前进才用 ``read_snapshot()`` 在一个只读事务里
        取 tasks/claims/results 三张表。

        先读位点、后取快照：期间若有新提交，快照可能已含新数据但位点记的是
        旧值，下一轮会再读一次（多读无害）；反过来把旧快照缓存到新位点下才会
        永久陈旧，这个顺序不会出现。

        旧版 store / 测试桩没有批量接口时原样返回 store，调用方退回逐卡读
        （行为与改造前完全一致）。
        """
        if not (hasattr(store, "read_snapshot") and hasattr(store, "commit_seq")):
            return store
        try:
            seq = int(store.commit_seq() or 0)
        except Exception:  # noqa: BLE001 —— 位点读失败就这轮退回逐卡
            return store
        key = str(getattr(store, "path", "") or id(store))
        with self._lock:
            if (self._store_snapshot_cache is not None
                    and self._store_key == key
                    and self._store_seq_cache == seq):
                return self._store_snapshot_cache
        try:
            data = store.read_snapshot()
        except Exception as exc:  # noqa: BLE001 —— 快照失败也不拖垮整轮刷新
            with self._lock:
                self._last_error = f"store snapshot: {type(exc).__name__}: {exc}"
            return store
        snap = StoreSnapshot(data.get("tasks") or {}, data.get("claims") or {},
                             data.get("results") or {})
        with self._lock:
            self._store_snapshot_cache = snap
            self._store_seq_cache = seq
            self._store_key = key
        return snap

    def _probe_remote(self, now: float) -> str:
        """远端 main SHA 探测（T-1062）：remote_head + 进程内 TTL 兜底。

        - TTL 内直接复用上次结论（含失败的空串），空闲 tick 不打网络；
        - ``HIVE_FETCH_ALWAYS=1`` 强制走老路径（返回空串，按 git_interval
          fetch/reset），保留 T-0216 的回退阀语义；
        - ls-remote 失败返回空串，调用方退回旧行为，不影响已有快照。
        """
        if (os.environ.get(FETCH_ALWAYS_ENV) or "").strip().lower() in (
                "1", "true", "always"):
            return ""
        if (self.remote_ttl > 0 and self._remote_probe_at
                and now - self._remote_probe_at < self.remote_ttl):
            return self._remote_probe_sha
        self._remote_probe_at = now
        try:
            sha = remote_head(self.dir) or ""
        except Exception:  # noqa: BLE001 —— 探测失败按「未确认」处理
            sha = ""
        self._remote_probe_sha = sha
        return sha

    def _relevant_changes(self, old: str, new: str) -> list[str] | None:
        """old..new 之间 tasks/、results/、agents/ 下的变更文件；失败返回 None。

        T-1062 轻量变更检测：返回空列表说明远端只动了无关文件（代码/文档等），
        快照内容不变，可跳过全量解析只推进 head 指针。
        """
        try:
            p = git(["diff", "--name-only", f"{old}..{new}", "--",
                     *_RELEVANT_PATHS], self.dir, check=False)
        except Exception:  # noqa: BLE001
            return None
        if p.returncode != 0:
            return None
        return [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]

    def refresh(self) -> None:
        # fetch/reset 可能几秒：不要在持锁时做，读请求继续用上一版快照。
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            if not (self.dir / ".git").exists():
                with self._lock:
                    self._last_error = f"{self.dir} 不是 git 仓"
                return
            now = time.time()
            backend_store = claim_backend() == "store"
            fetch_err = ""
            prev_head = self._head_sha
            head = prev_head

            # -- T-1062：refresh 开头先比对远端 head（remote_head + TTL）-------
            # 远端没变就整轮提前返回：不 fetch、不 reset、不解析 500+ 卡，只更新
            # updated_at。绝大多数 tick 都走这条路，git 子进程数为 0。
            remote_sha = self._probe_remote(now)
            remote_unchanged = bool(remote_sha and self._head_sha
                                    and remote_sha == self._head_sha)
            if remote_unchanged and not backend_store:
                with self._lock:
                    self._updated_at = now
                    self._last_error = ""
                return

            if not remote_unchanged:
                # 远端变了 → 立即抓；探测失败（网络抖动）或首次刷新 → 退回旧的
                # git_interval 节流行为，不影响已有快照。
                due = (now - self._last_git >= self.git_interval)
                changed = bool(remote_sha and (not prev_head
                                               or remote_sha != prev_head))
                if changed or due:
                    expected = remote_sha
                    for attempt in range(2):
                        try:
                            git_net(["fetch", "--prune", "origin"], self.dir)
                            git(["reset", "--hard", "-q", "origin/main"], self.dir)
                        except HiveError as exc:
                            fetch_err = (str(exc).splitlines()[0]
                                         if str(exc) else "fetch failed")
                            break
                        self._last_git = now
                        actual = rev_parse(self.dir, "HEAD") or ""
                        if (attempt == 0 and actual and expected
                                and actual != expected):
                            # 并发推送：reset 后 HEAD 与探测时的远端 SHA 不符，
                            # 重试一次；仍不符就接受实际 HEAD，下一轮再比对，
                            # 不在单次 refresh 里死循环。
                            continue
                        head = actual or expected or head
                        break
                    if fetch_err:
                        # 网络失败就继续用上一版快照；下轮（TTL/节流后）再试。
                        self._last_git = now
                        with self._lock:
                            self._last_error = fetch_err
                        try:
                            head = rev_parse(self.dir, "HEAD") or head
                        except Exception:  # noqa: BLE001
                            pass

            # 0) T-1061：store 快照位点（命中缓存只查一次 meta）
            store = None
            snap = None
            snap_key = None
            if backend_store:
                store = local_store()
                if store is not None:
                    snap = self._store_read(store)
                    if isinstance(snap, StoreSnapshot):
                        with self._lock:
                            snap_key = (self._store_key, self._store_seq_cache)

            if not head:
                try:
                    head = rev_parse(self.dir, "HEAD") or ""
                except Exception:  # noqa: BLE001 —— HEAD 读不到就退回完整刷新
                    head = ""

            # T-1062：head 变了但 main 上只有无关文件（tasks/results/agents 之外）
            # 变动 → 快照内容不变，跳过全量解析，只推进 head 指针。
            if (self._snapshot_valid and prev_head and head
                    and head != prev_head):
                relevant = self._relevant_changes(prev_head, head)
                if relevant == []:
                    with self._lock:
                        store_same = ((not backend_store)
                                      or self._snapshot_store_key == snap_key)
                    if store_same:
                        with self._lock:
                            self._head_sha = head
                            self._snapshot_head = head
                            self._updated_at = now
                            if not fetch_err:
                                self._last_error = ""
                        return

            # 0b) 空闲快路径（T-1061/T-1062 汇合）：工作区 HEAD 与 store 位点
            #     都没变 → 直接复用上一版快照，不重解析、不读表。
            if self._snapshot_valid and head and head == self._snapshot_head:
                if not backend_store:
                    with self._lock:
                        self._updated_at = now
                        if not fetch_err:
                            self._last_error = ""
                    return
                if snap_key is not None and snap_key == self._snapshot_store_key:
                    with self._lock:
                        self._updated_at = now
                        if not fetch_err:
                            self._last_error = ""
                    return

            h = Hive(self.dir)
            try:
                cards = h.cards()
                agents = h.agents()
            except HiveError as exc:
                with self._lock:
                    self._last_error = str(exc)
                return
            claims: dict[str, dict] = {}
            results: dict[str, dict] = {}
            statuses: dict[str, dict] = {}

            # 1a) store 模式：运行时状态以 store 为准（**仅在 store 有有效租约时**）
            #     规则与 hive.overlay_store_state 共用一份实现：没有租约就退回
            #     Git 卡面，否则 Git 侧 close/land 的终态会被陈旧 store 翻回去。
            if store is not None:
                if snap is not None:
                    # T-1061：一次只读事务取全量快照再按 tid O(1) 查；
                    # 位点没前进直接复用内存快照（空闲 tick 零表读取）。
                    for tid in list(cards):
                        if isinstance(cards.get(tid), dict):
                            cards[tid] = overlay_store_state(cards[tid], snap)
                    for tid in cards:
                        claim = snap.claim_info(tid)
                        if claim:
                            claim = dict(claim)
                            claim["agent"] = claim.get("owner") or ""
                            # lease_until 必须是带时区的 ISO 串（T-0506 实测教训）：
                            # 这里原来手写 datetime.fromtimestamp(epoch) 忘了 tz，
                            # 产出 naive 串，_rows 里 parse_iso(x) < now() 直接
                            # TypeError（naive vs aware），hive_whoami 全挂。
                            # 统一走 lease_until_iso（tz-aware，含脏数据兜底）。
                            claim["lease_until"] = lease_until_iso(
                                claim.get("lease_until"))
                            claims[tid] = claim
                        res = snap.result_info(tid)
                        if res:
                            body = res.get("payload") if isinstance(res.get("payload"), dict) else {}
                            out = dict(body) if body else {}
                            out.update({"task": tid, "status": res.get("status") or "",
                                        "agent": res.get("agent") or "",
                                        "accepted_at": res.get("accepted_at") or "",
                                        "archived_at": res.get("archived_at") or "",
                                        "archive_sha": res.get("archive_sha") or ""})
                            results[tid] = out

            # 1) close 后归档到 main 的 results/（纯文件，最快）
            for p in sorted((h.dir / "results").glob("T-*.json")):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and p.stem not in results:
                    results[p.stem] = data

            # 2) 在飞卡才查 claim/res/status 分支（通常几十张，不是几百张）
            #    先用一次 git cat-file --batch 预热在飞卡的 status ref（T-1061）：
            #    不预热的话每张在飞卡各起一个 git show，523 卡里 111 张在飞卡
            #    实测 5s+，是批量 store 读之后 refresh 的主要剩余开销。
            flight = {tid: c for tid, c in cards.items()
                      if c.get("state") in _CACHE_STATES or c.get("owner")}
            if flight:
                try:
                    have = existing_ref_tids(h.dir, "status")
                    merged = dict(getattr(h, "_ref_cache", None) or {})
                    to_batch: list[str] = []
                    for tid, card in flight.items():
                        spec = status_prime_specs({tid: card}, kinds=("status",))
                        spec = spec[0] if spec else ""
                        if not spec:
                            continue
                        if have is not None and tid not in have:
                            merged[spec] = None   # 不存在的 ref 直接记缺失，零子进程
                        else:
                            to_batch.append(spec)
                    if to_batch:
                        batch = read_ref_files_batch(h.dir, to_batch)
                        if batch:
                            merged.update(batch)
                    if merged or to_batch:
                        h._ref_cache = merged
                except Exception:  # noqa: BLE001 批量只是加速器，失败逐卡回退
                    pass
            for tid, card in cards.items():
                state = card.get("state")
                if state not in _CACHE_STATES and not card.get("owner"):
                    continue
                try:
                    if claim_backend() != "store":
                        claim = h.claim_info(tid)
                        if isinstance(claim, dict):
                            claims[tid] = claim
                    if tid not in results:
                        res = h.result_info(tid)
                        if isinstance(res, dict):
                            results[tid] = res
                    st = h.status_info(tid)
                    if isinstance(st, dict):
                        statuses[tid] = st
                except HiveError:
                    continue

            # 派生行在这里一次算好（不持锁，读者继续用旧快照）；
            # 下面和 _cards 等一起在锁内一次性替换，读者要么拿到完整旧版、
            # 要么拿到完整新版，不会看到半新半旧的组合（T-1060）。
            rows = build_task_rows(cards, claims, results, h.display_state)
            row_index = {r["id"]: r for r in rows}

            with self._lock:
                self._cards = cards
                self._agents = agents
                self._claims = claims
                self._results = results
                self._statuses = statuses
                self._rows = rows
                self._row_index = row_index
                self._snapshot_head = head
                self._head_sha = head
                self._snapshot_store_key = snap_key
                self._snapshot_valid = True
                self._updated_at = now
                self._last_error = ""
        finally:
            self._refresh_lock.release()

    # -- 读接口（浅拷贝，防止工具改到缓存） -------------------------------- #
    def cards(self) -> dict[str, dict]:
        with self._lock:
            return {tid: dict(card) for tid, card in self._cards.items()}

    def card(self, tid: str) -> dict | None:
        with self._lock:
            card = self._cards.get(str(tid))
            return dict(card) if isinstance(card, dict) else None

    def agents(self) -> dict[str, dict]:
        with self._lock:
            return {name: dict(cfg) for name, cfg in self._agents.items()}

    def agent(self, name: str) -> dict | None:
        with self._lock:
            cfg = self._agents.get(str(name))
            return dict(cfg) if isinstance(cfg, dict) else None

    def claim_info(self, tid: str) -> dict | None:
        with self._lock:
            item = self._claims.get(str(tid))
            return dict(item) if isinstance(item, dict) else None

    def result_info(self, tid: str) -> dict | None:
        with self._lock:
            item = self._results.get(str(tid))
            return dict(item) if isinstance(item, dict) else None

    def status_info(self, tid: str) -> dict | None:
        with self._lock:
            item = self._statuses.get(str(tid))
            return dict(item) if isinstance(item, dict) else None

    def rows(self) -> list[dict]:
        """派生行的浅拷贝列表（每条 dict 拷贝，防止工具改到缓存）。"""
        with self._lock:
            return [dict(r) for r in self._rows]

    def row(self, tid: str) -> dict | None:
        with self._lock:
            item = self._row_index.get(str(tid))
            return dict(item) if isinstance(item, dict) else None


class CachedHive:
    """只读方法的缓存视图；写方法/未覆盖属性委托给真实 Hive。"""

    def __init__(self, hive_dir: str | Path, cache: ReadCache):
        self._real = Hive(hive_dir)
        self._cache = cache

    @property
    def dir(self) -> Path:
        return self._real.dir

    def cards(self) -> dict[str, dict]:
        return self._cache.cards()

    def card(self, tid: str) -> dict:
        card = self._cache.card(tid)
        if card is None:
            raise HiveError(f"没有任务 {tid}")
        return card

    def agents(self) -> dict[str, dict]:
        return self._cache.agents()

    def agent(self, name: str) -> dict:
        cfg = self._cache.agent(name)
        if cfg is None:
            raise HiveError(f"没有登记 agent {name}")
        return cfg

    def claim_info(self, tid: str):
        return self._cache.claim_info(tid)

    def result_info(self, tid: str):
        return self._cache.result_info(tid)

    def status_info(self, tid: str):
        return self._cache.status_info(tid)

    def rows(self) -> list[dict]:
        """预计算好的派生行（T-1060）：_rows/whoami/stats 直接读这里。"""
        return self._cache.rows()

    def row(self, tid: str) -> dict | None:
        return self._cache.row(tid)

    def dep_done(self, dep: str) -> bool:
        res = self.result_info(dep)
        return bool(res and res.get("status") == "done")

    def landable(self) -> list[str]:
        cards = self.cards()
        out = []
        for tid, card in cards.items():
            if card.get("state") == "done":
                continue
            res = self.result_info(tid)
            if not res or res.get("status") != "done":
                continue
            if any(v.get("code") for v in (res.get("verify") or [])):
                continue
            if any((cards.get(d) or {}).get("state") != "done"
                   for d in (card.get("depends_on") or [])):
                continue
            out.append(tid)
        return sorted(out)

    def __getattr__(self, name):
        return getattr(self._real, name)

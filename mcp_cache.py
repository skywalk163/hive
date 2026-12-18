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

from hive import (Hive, HiveError, IN_FLIGHT_STATES, PRIORITY_ORDER,
                  claim_backend, git, git_net, lease_until_iso, local_store,
                  now, overlay_store_state, parse_iso)

# 只缓存「在飞」卡的 claim/result；已 close 的卡从 main 的 results/ 文件读。
_CACHE_STATES = set(IN_FLIGHT_STATES) | {"assigned", "running", "submitted"}

# 刷新周期可环境变量覆盖（T-1060 规模止血）：
# 实测 500+ 卡 + 13 个 clone 时，单次 refresh 需要 git fetch+reset ~13s +
# 解析 517 卡 ~16s ≈ 29s；旧默认 2s 让后台线程永远满负荷，且末尾批量换
# 快照时持锁，把 whoami 拖到 200ms~1s。调大周期后 CPU 占用降到 1/5，
# 可见性延迟对人工派单无感。显式构造参数仍优先于环境变量。
INTERVAL_ENV = "HIVE_MCP_CACHE_INTERVAL"
GIT_INTERVAL_ENV = "HIVE_MCP_CACHE_GIT_INTERVAL"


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


class ReadCache:
    def __init__(self, hive_dir: str | Path, interval: float | None = None,
                 git_interval: float | None = None):
        self.dir = Path(hive_dir).expanduser().resolve()
        interval = _env_float(INTERVAL_ENV, 2.0) if interval is None else interval
        git_interval = (_env_float(GIT_INTERVAL_ENV, 10.0)
                        if git_interval is None else git_interval)
        self.interval = max(0.5, float(interval))
        self.git_interval = max(self.interval, float(git_interval))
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
            if now - self._last_git >= self.git_interval:
                try:
                    git_net(["fetch", "--prune", "origin"], self.dir)
                    git(["reset", "--hard", "-q", "origin/main"], self.dir)
                    self._last_git = now
                except HiveError as exc:
                    # 网络失败就继续用上一版快照；10s 后再试，不要每 2s 打一次。
                    self._last_git = now
                    with self._lock:
                        self._last_error = str(exc).splitlines()[0]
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
            if claim_backend() == "store":
                store = local_store()
                if store is not None:
                    for tid in list(cards):
                        if isinstance(cards.get(tid), dict):
                            cards[tid] = overlay_store_state(cards[tid], store)
                    for tid in cards:
                        claim = store.claim_info(tid)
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
                        res = store.result_info(tid)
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

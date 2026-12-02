#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系列任务聚合（T-0606）：把一批同 ``series`` 的卡当成一个只读逻辑组。

系列**不是调度单元**：

- 不新增状态、不新增租约、不新增锁；卡的领取仍然逐卡原子。
- 系列删掉之后，卡的一切行为不变（卡片只是多了一个不会被执行引擎读取的字段）。
- 聚合每次从卡面实时算，不落库、不缓存（几百张卡的量级，一次遍历足够）。
- 跳号（例如 T-0596 被别的项目占用）只用于展示，**绝不**自动补进成员。

对外入口：

    check_series_slug(value) -> str
    collect(cards) -> dict[str, Series]
    complete(cards, series=None) -> (bool, reasons)
    brief(series, cards) -> str
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# slug 规则与 project 完全一致：复用同一份正则，避免两处规则漂移。
SERIES_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SERIES_RULE = ("系列名必须是 1~32 位小写字母/数字/连字符，以字母或数字开头"
               "（[a-z0-9][a-z0-9-]{0,31}），不含大写、中文、斜杠")

DEFAULT_ROLE = "main"
SERIES_ROLES = ("main", "verify", "docs", "followup")

# 终态：done=已合入/验收通过；closed=明确作废（卡面必须有作废理由）。
DONE_STATE = "done"
CLOSED_STATE = "closed"
# 这些状态一律视为「没做完」。列全是为了 reasons 说人话，不做兜底猜谜。
OPEN_STATES = ("ready", "assigned", "running", "submitted",
               "blocked", "shelved", "failed")

_TID_RE = re.compile(r"^T-(\d{3,})$")
# gaps 只在一个有限的号段内枚举：series 成员一旦拉到 T-0001 与 T-9999，
# 中间几千个空号没有展示价值，还会把看板抽屉撑爆。
GAP_SPAN_LIMIT = 500


class SeriesError(ValueError):
    """系列名 / 角色不合法。"""


def check_series_slug(value) -> str:
    """校验并归一化系列名；空值不算合法（series 必须显式给出）。"""
    if isinstance(value, (list, tuple)):
        if len(value) > 1:
            raise SeriesError("--series 只能给一个系列名")
        value = value[0] if value else None
    name = "" if value is None else str(value).strip()
    if not SERIES_SLUG_RE.match(name):
        raise SeriesError(f"非法系列名 {name!r}：{SERIES_RULE}")
    return name


def series_of(card) -> str:
    """卡所属系列（缺省空串 = 不属于任何系列）。"""
    return str((card or {}).get("series") or "").strip()


def series_role_of(card) -> str:
    """卡在系列里的角色；缺省 ``main``。只影响收尾核验口径，不影响领取。"""
    role = str((card or {}).get("series_role") or "").strip()
    return role if role in SERIES_ROLES else DEFAULT_ROLE


def tid_number(tid) -> int | None:
    m = _TID_RE.match(str(tid or "").strip())
    return int(m.group(1)) if m else None


def card_state(card) -> str:
    """取显示态。``state`` 优先（看板快照的行就是显示态），其次 ``card_state``。"""
    card = card or {}
    return str(card.get("state") or card.get("card_state") or "").strip()


def close_reason_of(card) -> str:
    """作废理由。``hive close`` 会把理由写进正文的「关闭作废」段落。"""
    card = card or {}
    explicit = str(card.get("close_reason") or "").strip()
    if explicit:
        return explicit
    text = str(card.get("_body") or card.get("body") or "")
    for line in text.splitlines():
        s = line.strip()
        if "关闭作废" in s or "完成关闭" in s:
            # close --note 为空时写的是「（未填原因）」——那是没给理由，不算有理由。
            if "未填原因" in s:
                return ""
            return s
    return ""


@dataclass
class Series:
    """一个系列的只读聚合结果。``members`` 只放真实成员，跳号永远不进这里。"""

    name: str
    members: list = field(default_factory=list)      # tid 字符串，按号数排序
    count: int = 0
    by_state: dict = field(default_factory=dict)
    by_role: dict = field(default_factory=dict)
    owners: list = field(default_factory=list)
    gaps: list = field(default_factory=list)         # 成员区间内不属于本系列的号
    complete: bool = False
    blocking: list = field(default_factory=list)     # 卡住完成的 tid
    reasons: list = field(default_factory=list)      # 人话原因（含 warning）

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "members": list(self.members),
            "count": self.count,
            "by_state": dict(self.by_state),
            "by_role": dict(self.by_role),
            "owners": list(self.owners),
            "gaps": list(self.gaps),
            "complete": self.complete,
            "blocking": list(self.blocking),
            "reasons": list(self.reasons),
        }

    def range_text(self) -> str:
        """成员号段展示：T-0590~T-0598（缺 T-0596）。"""
        nums = [n for n in (tid_number(t) for t in self.members) if n is not None]
        if not nums:
            return "—"
        lo, hi = min(nums), max(nums)
        tail = "（缺 %s）" % "、".join(_fmt_num(n) for n in self.gaps) if self.gaps else ""
        if lo == hi:
            return _fmt_num(lo) + tail
        return "%s~%s%s" % (_fmt_num(lo), _fmt_num(hi), tail)


def _fmt_num(n: int) -> str:
    return f"T-{n:04d}"


def _iter_cards(cards):
    """``{tid: card}`` 或 ``[card, ...]`` 都接受；逐个产出 ``(tid, card)``。"""
    if isinstance(cards, dict):
        for tid, card in cards.items():
            if isinstance(card, dict):
                yield str(tid), card
        return
    for card in cards or []:
        if isinstance(card, dict) and card.get("id"):
            yield str(card["id"]), card


def _member_key(item) -> tuple:
    tid, _card = item
    n = tid_number(tid)
    # 号数排序；解析不了号的排最后，按字符串稳定排序。
    return (0, n, tid) if n is not None else (1, 0, tid)


def _gaps_of(tids) -> list:
    nums = sorted(n for n in (tid_number(t) for t in tids) if n is not None)
    if len(nums) < 2:
        return []
    have = set(nums)
    lo, hi = nums[0], nums[-1]
    if hi - lo > GAP_SPAN_LIMIT:
        return []
    return [n for n in range(lo, hi + 1) if n not in have]


def _judge(items) -> tuple:
    """返回 ``(complete, reasons, blocking)``。

    判定口径（与任务书一致）：

    - 所有成员必须是终态 ``done`` / ``closed``；
    - ``closed`` 卡面必须有作废理由（close --note 为空的不算）；
    - 有 ``series_role: verify`` 的卡时，这些卡必须全部 ``done``；
    - 一张 verify 卡都没有时给 warning（不卡完成，避免老系列被卡死）。
    """
    reasons: list = []
    blocking: list = []
    has_verify = False

    def block(tid):
        if tid not in blocking:
            blocking.append(tid)

    for tid, card in items:
        state = card_state(card)
        role = series_role_of(card)
        owner = str(card.get("owner") or card.get("claim_agent") or "").strip()
        if role == "verify":
            has_verify = True
            if state != DONE_STATE:
                reasons.append(
                    f"{tid} 是收尾核验卡，状态 {state or '未知'}，必须 done")
                block(tid)
        if state == CLOSED_STATE:
            if not close_reason_of(card):
                reasons.append(f"{tid} 已 closed 但卡面没有作废理由")
                block(tid)
            continue
        if state == DONE_STATE:
            continue
        if role == "verify":
            # verify 的专属原因已经点过名，不再重复一条通用原因。
            continue
        reasons.append(
            f"{tid} 状态 {state or '未知'}（owner={owner or '-'}），未完成")
        block(tid)

    if not has_verify:
        # warning 不进 blocking，因此不改变 complete。
        reasons.append("无收尾核验卡")
    return (not blocking), reasons, blocking


def collect(cards) -> dict:
    """一次遍历聚合成 ``{series: Series}``；成员按卡号数值排序。"""
    groups: dict = {}
    for tid, card in _iter_cards(cards):
        name = series_of(card)
        if not name:
            continue
        groups.setdefault(name, []).append((tid, card))

    out: dict = {}
    for name, items in groups.items():
        items.sort(key=_member_key)
        tids = [tid for tid, _ in items]
        by_state: dict = {}
        by_role: dict = {}
        owners: list = []
        for _tid, card in items:
            state = card_state(card) or "unknown"
            by_state[state] = by_state.get(state, 0) + 1
            role = series_role_of(card)
            by_role[role] = by_role.get(role, 0) + 1
            owner = str(card.get("owner") or card.get("claim_agent") or "").strip()
            if owner and owner not in owners:
                owners.append(owner)
        complete_, reasons, blocking = _judge(items)
        out[name] = Series(
            name=name,
            members=tids,
            count=len(tids),
            by_state=by_state,
            by_role=by_role,
            owners=owners,
            gaps=_gaps_of(tids),
            complete=complete_,
            blocking=blocking,
            reasons=reasons,
        )
    return out


def complete(cards, series=None) -> tuple:
    """``(bool, reasons)``。``series`` 为 None 时要求**所有**系列都完成。"""
    groups = collect(cards)
    if series is None:
        names = sorted(groups)
        if not names:
            return False, ["没有任何带 series 的卡"]
    else:
        names = [series.name if isinstance(series, Series) else str(series)]
    ok = True
    reasons: list = []
    prefix = len(names) > 1
    for name in names:
        s = groups.get(name)
        if s is None:
            ok = False
            reasons.append(f"系列 {name} 没有任何成员")
            continue
        if not s.complete:
            ok = False
        for reason in s.reasons:
            reasons.append(f"{name}: {reason}" if prefix else reason)
    return ok, reasons


def _card_of(cards, tid) -> dict:
    if isinstance(cards, dict):
        card = cards.get(tid)
        return card if isinstance(card, dict) else {}
    for card in cards or []:
        if isinstance(card, dict) and str(card.get("id") or "") == tid:
            return card
    return {}


def brief(series, cards) -> str:
    """给计划 / 留言用的一屏简报：卡号-标题-状态-owner，跳号显式标注。"""
    s = series if isinstance(series, Series) else collect(cards).get(str(series))
    if s is None:
        return f"没有系列 {series}"
    done = s.by_state.get(DONE_STATE, 0)
    head = f"{s.name}  {s.count} 张 · done {done}/{s.count}"
    if s.gaps:
        head += " · 跳号 " + "、".join(_fmt_num(n) for n in s.gaps)
    if not s.complete:
        head += " · 未完成"
    lines = [head]

    gap_set = set(s.gaps)
    items = []
    for tid in s.members:
        n = tid_number(tid)
        items.append((0, n if n is not None else 0, tid))
    for n in s.gaps:
        items.append((0, n, _fmt_num(n)))
    items.sort()

    for _flag, _n, tid in items:
        if _n in gap_set and tid not in s.members:
            lines.append(f"  {tid}  —— 跳号：该号不属于本系列")
            continue
        card = _card_of(cards, tid)
        state = card_state(card) or "unknown"
        owner = str(card.get("owner") or card.get("claim_agent") or "").strip() or "-"
        title = str(card.get("title") or "").strip()
        role = series_role_of(card)
        role_tag = "" if role == DEFAULT_ROLE else f" [{role}]"
        lines.append(f"  {tid}  {state:<9} owner={owner:<12} {title}{role_tag}".rstrip())
    return "\n".join(lines)


def verify_progress(series, cards) -> tuple:
    """``(done, total)``：系列内 ``series_role: verify`` 的完成数 / 总数。"""
    verify = [t for t in series.members
              if series_role_of(_card_of(cards, t)) == "verify"]
    done = sum(1 for t in verify
               if card_state(_card_of(cards, t)) == DONE_STATE)
    return done, len(verify)


def last_activity(series, cards) -> str:
    """系列最近活动（成员里最新的一个时间戳）；没有就返回空串。"""
    stamps: list = []
    for tid in series.members:
        card = _card_of(cards, tid)
        for key in ("_activity", "finished_at", "claimed_at",
                    "pushed_at", "created", "created_at"):
            value = str(card.get(key) or "").strip()
            if value:
                stamps.append(value)
    return max(stamps) if stamps else ""


def detail_rows(series, cards) -> list:
    """抽屉/明细表用的行：真实成员 + 跳号占位。跳号永远不是成员。"""
    items = []
    for tid in series.members:
        n = tid_number(tid)
        items.append((0, n if n is not None else 0, tid, False))
    for n in series.gaps:
        items.append((0, n, _fmt_num(n), True))
    items.sort()

    out: list = []
    for _flag, _n, tid, is_gap in items:
        if is_gap:
            out.append({"id": tid, "gap": True,
                        "note": "该号不属于本系列"})
            continue
        card = _card_of(cards, tid)
        out.append({
            "id": tid,
            "gap": False,
            "title": str(card.get("title") or ""),
            "project": str(card.get("project") or "default"),
            "state": card_state(card),
            "owner": str(card.get("owner") or ""),
            "role": series_role_of(card),
            "duration_s": int(card.get("duration_s") or 0),
        })
    return out
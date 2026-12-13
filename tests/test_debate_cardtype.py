"""T-0817：辩论卡型与轮次调度（hive 侧）。

只测 hive 自己的东西：卡面 debate 块的解析/写回、ready→debating→judged 状态机、
`hive debate open/say/close`、HIVE_DEBATE 开关与版本门。

边界（卡上写明）：不测裁决、不测事件投影、不碰 results/<tid>/debate.jsonl —— 那些是
T-0818 的。这里也不改 claim/lease/land，所以断言里刻意盯住「卡 state 不动」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive  # noqa: E402


BLOCK = """debate:
  roles: proposer,challenger,synthesizer,judge
  max_rounds: 3
  require_evidence: true
  max_chars: 4000
"""


def _add_block(world, tid: str, block: str = BLOCK) -> None:
    """把 debate 块塞进卡面（`task new` 不认识这个块，测试自己写）。"""
    p = world.hive1 / "tasks" / f"{tid}.md"
    text = p.read_text(encoding="utf-8")
    end = text.index("\n---\n", 4) + 1
    p.write_text(text[:end] + block + text[end:], encoding="utf-8")


def _debate(world, *args, on: bool = True, check: bool = False):
    return world.hive("debate", *args, check=check,
                      env={"HIVE_DEBATE": "1" if on else ""})


def _open(world, tid: str, *, proposer="p", challenger="c", synthesizer="s", check=False):
    extra = []
    if proposer:
        extra += ["--proposer", proposer]
    if challenger:
        extra += ["--challenger", challenger]
    if synthesizer:
        extra += ["--synthesizer", synthesizer]
    return _debate(world, "open", tid, *extra)


# ------------------------------------------------------------------ 卡面语法 ---


def test_块能解析且原样写回(tmp_path):
    p = tmp_path / "T-9001.md"
    p.write_text("---\ntask_id: T-9001\nstate: ready\n" + BLOCK + "---\n正文\n",
                 encoding="utf-8")
    data, body = hive.parse_card(p)
    block = data["debate"]
    assert block["roles"] == "proposer,challenger,synthesizer,judge"
    assert block["max_rounds"] == 3
    assert block["require_evidence"] is True
    assert block["max_chars"] == 4000

    hive.write_card(p, data, body)
    again, _ = hive.parse_card(p)
    assert again["debate"] == block
    assert again["state"] == "ready"


def test_块内列表能来回(tmp_path):
    p = tmp_path / "T-9002.md"
    p.write_text("---\ntask_id: T-9002\ndebate:\n  roles:\n    - proposer\n"
                 "    - challenger\n  max_rounds: 2\n---\n正文\n", encoding="utf-8")
    data, body = hive.parse_card(p)
    assert data["debate"]["roles"] == ["proposer", "challenger"]
    hive.write_card(p, data, body)
    assert hive.parse_card(p)[0]["debate"]["roles"] == ["proposer", "challenger"]


def test_没有块的卡照旧解析(tmp_path):
    """回归：普通卡（含 paths 列表）不能被块语法带偏。"""
    p = tmp_path / "T-9003.md"
    p.write_text("---\ntask_id: T-9003\npaths:\n  - hive.py\n  - tests\n"
                 "verify:\n  - true\n---\n正文\n", encoding="utf-8")
    data, _ = hive.parse_card(p)
    assert data["paths"] == ["hive.py", "tests"]
    assert data["verify"] == ["true"]


# ---------------------------------------------------------------- 开关与版本 ---


def test_开关默认关闭时拒绝并给开启方式(world):
    world.add_task("T-9101")
    r = _debate(world, "open", "T-9101", on=False)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "HIVE_DEBATE" in out and "默认关闭" in out


def test_开关关闭时help仍可用(world):
    r = _debate(world, "--help", on=False, check=True)
    assert "open" in r.stdout and "close" in r.stdout


def test_版本门取release_json并拒绝更老的本机版本():
    rel = json.loads((ROOT / "release.json").read_text(encoding="utf-8"))
    assert rel.get("debate_min_version"), "release.json 缺 debate_min_version"
    assert hive.debate_min_version() == rel["debate_min_version"]
    hive.debate_version_gate()          # 本机版本够：不抛
    assert hive._vtuple("0.16.9") < hive._vtuple(rel["debate_min_version"])


# ------------------------------------------------------------------ 状态机 ---


def test_非辩论卡一个字节都不改(world):
    world.add_task("T-9102")
    p = world.hive1 / "tasks" / "T-9102.md"
    before = p.read_text(encoding="utf-8")
    r = _open(world, "T-9102")
    assert r.returncode != 0
    assert "debate 块" in (r.stdout + r.stderr)
    assert p.read_text(encoding="utf-8") == before


def test_open进入debating且不动卡state(world):
    world.add_task("T-9103")
    _add_block(world, "T-9103")
    _open(world, "T-9103", check=True)
    card = world.card("T-9103")
    assert card["debate_state"] == "debating"
    assert card["debate_round"] == 1
    assert "challenger=c" in card["debate_speakers"]
    # 关键：辩论态不进 state，既有监听器看不见新状态
    assert card["state"] == "ready"


def test_缺challenger进blocked补齐后从原轮次继续(world):
    world.add_task("T-9104")
    _add_block(world, "T-9104")
    _open(world, "T-9104", challenger="", check=False)
    card = world.card("T-9104")
    assert card["debate_state"] == "blocked"
    assert "challenger" in card["debate_blocked_reason"]
    assert card["state"] == "ready"

    _debate(world, "say", "T-9104", "--role", "proposer",
            "--claims", "A", "--refs", "commit:abc")   # 不在辩论中：拒绝
    assert world.card("T-9104")["debate_state"] == "blocked"

    _open(world, "T-9104", check=True)
    card = world.card("T-9104")
    assert card["debate_state"] == "debating"
    assert card["debate_round"] == 1
    assert "debate_blocked_reason" not in card


def test_say按角色推进轮次(world):
    world.add_task("T-9105")
    _add_block(world, "T-9105")
    _open(world, "T-9105", check=True)
    _debate(world, "say", "T-9105", "--role", "challenger",
            "--claims", "论据", "--refs", "commit:abc", check=True)
    assert world.card("T-9105")["debate_round"] == 1     # 本轮没齐，不推进
    _debate(world, "say", "T-9105", "--role", "proposer",
            "--claims", "主张", "--refs", "test:tests/test_debate_cardtype.py", check=True)
    _debate(world, "say", "T-9105", "--role", "synthesizer",
            "--claims", "综述", "--refs", "fixture:fx1", check=True)
    card = world.card("T-9105")
    assert card["debate_round"] == 2
    assert len(card["debate_log"]) == 3
    assert card["debate_log"][0].startswith("r1|challenger|")
    assert card["state"] == "ready"


def test_轮次乱序与重复发言被拒绝(world):
    world.add_task("T-9106")
    _add_block(world, "T-9106")
    _open(world, "T-9106", check=True)
    r = _debate(world, "say", "T-9106", "--role", "proposer", "--round", "2",
                "--claims", "x", "--refs", "commit:abc")
    assert r.returncode != 0 and "乱序" in (r.stdout + r.stderr)
    _debate(world, "say", "T-9106", "--role", "proposer",
            "--claims", "x", "--refs", "commit:abc", check=True)
    r = _debate(world, "say", "T-9106", "--role", "proposer",
                "--claims", "y", "--refs", "commit:abd")
    assert r.returncode != 0 and "发过言" in (r.stdout + r.stderr)
    r = _debate(world, "say", "T-9106", "--role", "judge",
                "--claims", "z", "--refs", "commit:abc")
    assert r.returncode != 0          # judge 不是发言角色


def test_缺引用与非法引用都进blocked(world):
    world.add_task("T-9107")
    _add_block(world, "T-9107")
    _open(world, "T-9107", check=True)
    _debate(world, "say", "T-9107", "--role", "proposer", "--claims", "空口主张")
    card = world.card("T-9107")
    assert card["debate_state"] == "blocked"
    assert "引用" in card["debate_blocked_reason"]

    _open(world, "T-9107", check=True)          # 补齐后能接着跑
    _debate(world, "say", "T-9107", "--role", "proposer",
            "--claims", "x", "--refs", "http://example.com")
    card = world.card("T-9107")
    assert card["debate_state"] == "blocked"
    assert "引用非法" in card["debate_blocked_reason"]


def test_超轮次与超预算进blocked(world):
    world.add_task("T-9108")
    _add_block(world, "T-9108", "debate:\n  roles: proposer,challenger\n"
                                "  max_rounds: 1\n  require_evidence: true\n"
                                "  max_chars: 12\n")
    r = _open(world, "T-9108", synthesizer="")
    assert r.returncode == 0                     # roles 里没有 synthesizer，不算缺
    _debate(world, "say", "T-9108", "--role", "proposer", "--claims", "太长了不行",
            "--refs", "commit:a")
    assert world.card("T-9108")["debate_state"] == "blocked"
    assert "预算超限" in world.card("T-9108")["debate_blocked_reason"]

    _open(world, "T-9108", synthesizer="", check=True)
    _debate(world, "say", "T-9108", "--role", "proposer", "--claims", "ok",
            "--refs", "commit:a", check=True)
    _debate(world, "say", "T-9108", "--role", "challenger", "--claims", "ok",
            "--refs", "commit:b", check=True)
    assert world.card("T-9108")["debate_round"] == 2
    _debate(world, "say", "T-9108", "--role", "proposer", "--claims", "ok",
            "--refs", "commit:c")
    card = world.card("T-9108")
    assert card["debate_state"] == "blocked"
    assert "max_rounds" in card["debate_blocked_reason"]


def test_close记录裁决且不能再开(world):
    world.add_task("T-9109")
    _add_block(world, "T-9109")
    _open(world, "T-9109", check=True)
    r = _debate(world, "close", "T-9109")                      # 没写理由
    assert r.returncode != 0 and "--reason" in (r.stdout + r.stderr)
    _debate(world, "close", "T-9109", "--reason", "B 的引用更扎实", "--role", "judge",
            check=True)
    card = world.card("T-9109")
    assert card["debate_state"] == "judged"
    assert "B 的引用更扎实" in card["debate_verdict"]
    assert card["state"] == "ready"
    r = _open(world, "T-9109")
    assert r.returncode != 0 and "已裁决" in (r.stdout + r.stderr)


def test_非法roles直接报错(world):
    world.add_task("T-9110")
    _add_block(world, "T-9110", "debate:\n  roles: proposer,referee\n  max_rounds: 2\n")
    r = _open(world, "T-9110")
    assert r.returncode != 0 and "未知角色" in (r.stdout + r.stderr)
    assert "debate_state" not in world.card("T-9110")   # 拒绝发生在写卡之前

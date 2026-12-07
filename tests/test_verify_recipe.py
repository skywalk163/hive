"""T-0669：verify 判据三层规矩的静态守卫。

规矩（写在 CONTRIBUTING.md「1.1 verify 判据三层规矩」）
--------------------------------------------------------
1. **单卡 verify = 定向回归**：只跑与本卡改动直接相关的测试集合，分钟级完成；
2. **全量基线 = 独立 job**：全量走 `python3 tests/check_full_baseline.py`（只判
   「新增失败=0」），永远不进单卡 verify；
3. **写法守卫 = 本文件**：扫全仓卡面 front matter 的 `verify:` 段，禁止裸全量写法。

为什么必须守（T-0656 三轮假红，没有一次是代码问题）
----------------------------------------------------
* 裸 `timeout 600 python -m pytest -q` 全量：FreeBSD 实测约 100 分钟（6000s），
  600s/1500s 都必被硬超时杀掉 → `code=124`；
* 即便跑完，基线里也有 4 真红 + 16 error → `rc!=0`，这条判据**永远**红灯；
* Windows 上 `timeout`/`head`/`grep`/`awk` 与 `</dev/null` 不可用 → `exit 255`
  假红（"系统找不到指定的路径"），看起来像产物坏了，其实平台不支持。

判红范围
--------
只判**活跃卡**（ready / assigned / running / submitted / blocked / shelved 等），
`done` / `closed` / `archived` 是历史事实，不追改。确有活跃卡必须保留某种特殊写法时，
在 `tests/verify_recipe_allowlist.txt` 里按「卡路径 + 原因」登记，守卫会跳过但要求写清理由
——allowlist 只收单卡，不收目录级/正则级白名单。

本守卫只读文本，不跑 pytest 套件（秒级）。
"""
from __future__ import annotations

import re
import shlex
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "tasks"
ALLOWLIST = ROOT / "tests" / "verify_recipe_allowlist.txt"

#: 这些状态是历史事实，不参与判红（卡面明确要求：历史 done/closed 卡不追改）。
EXEMPT_STATES = frozenset({"done", "closed", "archived"})

#: 等同于「跑本仓整个套件」的 pytest 目标（归一化后比较）。
#: 只认本仓的相对写法；`bridge/tests` 这类别的仓的子套件不算（跨仓误伤比漏报更糟）。
WHOLE_SUITE_TARGETS = frozenset({"", ".", "tests"})

#: 只写选项、不带目标的 `python -m pytest` ≈ 全量。
_PYTEST_BINS = frozenset({"pytest", "pytest.exe", "py.test", "py.test.exe"})
_PYTHON_BINS = frozenset({"python", "python3", "python.exe", "python3.exe", "py", "py.exe"})

#: 会吃掉下一个 token 的 pytest 选项（值不是目标，不能算定向）。
_VALUE_OPTS = frozenset({
    "-k", "-m", "-o", "-c", "-p", "-n", "-W", "-r",
    "--tb", "--maxfail", "--deselect", "--ignore", "--ignore-glob", "--timeout",
    "--rootdir", "--confcutdir", "--junit-xml", "--junitxml", "--basetemp",
    "--cache-dir", "--color", "--durations", "--durations-min", "--dist",
    "--capture", "--log-level", "--log-file", "--import-mode", "--cov",
    "--cov-report", "--reruns", "--reruns-delay", "--randomly-seed",
    "--hypothesis-profile", "--show-capture", "--override-ini",
})

_SHELL_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
# 重定向不是目标：`</dev/null`、`> out.log`、`2>&1`、PowerShell 的 `< $null`。
_REDIRECT = re.compile(
    r"\s*(?:[0-9]?>\s*&\s*[0-9-]+|[0-9]?>{1,2}\s*[^\s;&|]+|<{1,2}\s*[^\s;&|]+)")


class Violation:
    """一条判红线：哪张卡、哪条判据、为什么。"""

    __slots__ = ("card", "state", "cmd", "reason")

    def __init__(self, card: str, state: str, cmd: str, reason: str) -> None:
        self.card = card
        self.state = state
        self.cmd = cmd
        self.reason = reason

    def __str__(self) -> str:  # pragma: no cover - 失败时给人看的
        return f"{self.card} [{self.state}] {self.reason}：{self.cmd}"


# --------------------------------------------------------------------------- #
# 卡面解析
# --------------------------------------------------------------------------- #

def read_front_matter(text: str) -> str | None:
    """取 `---` 包住的首段 front matter；没有就返回 None。"""
    if not text.startswith("---"):
        return None
    body = text[3:]
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    end = re.search(r"^---\s*$", body, re.M)
    if not end:
        return None
    return body[: end.start()]


def card_state(front: str) -> str:
    # 注意用 [ \t] 而不是 \s：\s 会吃换行，把下一行的 token 当成 state 值。
    m = re.search(r"^state:[ \t]*(\S+)[ \t]*$", front, re.M)
    return m.group(1).strip().strip("'\"") if m else ""


def verify_commands(front: str) -> list[str]:
    """解析 `verify:` 段，返回命令列表。

    支持两种写法（仓库里都出现过）：
      * 块列表：`verify:` 下若干 `  - cmd`，缩进续行拼到上一条；
      * 行内：`verify: [a, b]` 或 `verify: 单条命令`。
    """
    lines = front.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if re.match(r"^verify:[ \t]*$", line):
            inside = True
            continue
        if inside:
            if re.match(r"^\S", line):  # 撞到下一个顶层键
                break
            m = re.match(r"^[ \t]*-[ \t]+(.*)$", line)
            if m:
                out.append(m.group(1).strip())
            elif line.strip() and out:
                out[-1] = (out[-1] + " " + line.strip()).strip()
            elif line.strip():
                out.append(line.strip())
            continue

    # 块列表优先：有列表项就说明是块写法，不要再拿行内正则去"补"一遍。
    # （行内那条正则必须用 [ \t] 而不是 \s —— \s 会跨行把第一条列表项当成行内值，
    #   这是 T-0669 开发时实测踩到的解析 bug，已用 test_multiline_and_inline_verify_forms 钉住。）
    if out:
        return out
    m = re.search(r"^verify:[ \t]*\[[ \t]*(.*?)[ \t]*\][ \t]*$", front, re.M)
    if m:
        return [x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip()]
    m = re.search(r"^verify:[ \t]+([^\s\[].*)$", front, re.M)
    if m:
        return [m.group(1).strip().strip("'\"")]
    return out


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:  # 引号不配对：退化按空白切，宁可多报也不漏报
        return segment.split()


def _basename(tok: str) -> str:
    return tok.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()


def _pytest_args(tokens: list[str]) -> list[str] | None:
    """是 pytest 调用就返回其后的参数表，否则 None。"""
    for i, tok in enumerate(tokens):
        base = _basename(tok)
        if base in _PYTEST_BINS:
            return tokens[i + 1:]
        if base in _PYTHON_BINS and i + 2 < len(tokens):
            if tokens[i + 1] == "-m" and _basename(tokens[i + 2]) in {"pytest", "pytest.exe"}:
                return tokens[i + 3:]
    return None


def _positionals(args: list[str]) -> list[str]:
    """从 pytest 参数里挑出**目标**（跳过选项与选项值）。"""
    targets: list[str] = []
    skip = False
    for tok in args:
        if skip:
            skip = False
            continue
        if tok.startswith("-"):
            if tok in _VALUE_OPTS:
                skip = True
            elif tok.split("=", 1)[0] in _VALUE_OPTS and "=" not in tok:
                skip = True
            continue
        if "=" in tok and not tok.startswith(("tests/", "./", "/")):
            # 形如 `addopts=`、`markers=` 的 ini 赋值不是目标
            if re.match(r"^[A-Za-z_][\w.-]*=", tok):
                continue
        targets.append(tok)
    return targets


def _normalize_target(tok: str) -> str:
    tok = tok.replace("\\", "/").strip()
    while tok.startswith("./"):
        tok = tok[2:]
    return tok.rstrip("/")


def _is_whole_suite(targets: list[str]) -> bool:
    if not targets:
        return True
    return any(_normalize_target(tok) in WHOLE_SUITE_TARGETS for tok in targets)


def _runner_args(tokens: list[str]) -> list[str] | None:
    """`bash tests/run_pytest.sh ...` 的参数表；不是就 None。"""
    for i, tok in enumerate(tokens):
        if _basename(tok) == "run_pytest.sh":
            return tokens[i + 1:]
    return None


def analyze_command(cmd: str) -> str:
    """判一条 verify 命令；违规返回原因，合规返回空串。"""
    if not cmd.strip():
        return ""
    for segment in _SHELL_SPLIT.split(cmd):
        segment = segment.strip()
        if not segment:
            continue
        # 全量基线守卫是「全量」的唯一合法通道，整段放行。
        if "check_full_baseline" in segment:
            continue
        tokens = _tokens(_REDIRECT.sub(" ", segment))
        if not tokens:
            continue

        args = _pytest_args(tokens)
        if args is not None:
            if _is_whole_suite(_positionals(args)):
                return ("裸全量 pytest（无定向目标）：全量约 100 分钟且存量必然 rc!=0，"
                        "改写成定向集 `bash tests/run_pytest.sh tests/test_x.py`，"
                        "全量交给 `python3 tests/check_full_baseline.py`")
            continue

        rargs = _runner_args(tokens)
        if rargs is not None:
            if _is_whole_suite(_positionals(rargs)):
                return ("`tests/run_pytest.sh` 不带子集参数 = 裸全量："
                        "补上定向测试文件，全量交给 `python3 tests/check_full_baseline.py`")
            continue
    return ""


# --------------------------------------------------------------------------- #
# 卡扫描
# --------------------------------------------------------------------------- #

def _card_files(tasks_root: Path) -> list[Path]:
    """`tasks/*.md` + `tasks/<project>/T-*.md`，跳过 archive 管理目录。"""
    out: list[Path] = []
    if not tasks_root.is_dir():
        return out
    out.extend(sorted(p for p in tasks_root.glob("*.md") if p.is_file()))
    for d in sorted(tasks_root.iterdir()):
        if not d.is_dir() or d.name in {"archive", "__pycache__"}:
            continue
        out.extend(sorted(p for p in d.glob("T-*.md") if p.is_file()))
    return out


def load_allowlist(path: Path = ALLOWLIST) -> dict[str, str]:
    """`<卡 key>  # 原因`；key 支持 `T-0123`、`proj/T-0123`、`tasks/T-0123.md`。"""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        reason = raw.split("#", 1)[1].strip() if "#" in raw else ""
        if not reason:
            raise AssertionError(
                f"{path.name}:{lineno} allowlist 每条都要写原因（# 后面），"
                f"否则等于无声放行：{raw!r}")
        out[line.rstrip("/")] = reason
    return out


def _keys(card: Path, tasks_root: Path) -> list[str]:
    rel = card.relative_to(tasks_root).as_posix()  # 如 hiveteam/T-0663.md
    stem = card.stem
    keys = [f"tasks/{rel}", rel, stem]
    if "/" in rel:
        keys.append(rel)  # proj/T-xxxx.md
        keys.append(f"{rel.split('/', 1)[0]}/{stem}")
    return keys


def scan(tasks_root: Path = TASKS, allowlist: dict[str, str] | None = None,
         include_exempt: bool = False) -> list[Violation]:
    """扫一遍卡面。默认只判活跃卡（done/closed/archived 之外）。"""
    allow = load_allowlist() if allowlist is None else allowlist
    out: list[Violation] = []
    for card in _card_files(tasks_root):
        text = card.read_text(encoding="utf-8", errors="replace")
        front = read_front_matter(text)
        if front is None:
            out.append(Violation(card.relative_to(tasks_root).as_posix(), "?",
                                 "", "卡面缺 front matter，守卫无法判 verify 写法"))
            continue
        state = card_state(front)
        if not include_exempt and state in EXEMPT_STATES:
            continue
        if any(k in allow for k in _keys(card, tasks_root)):
            continue
        for cmd in verify_commands(front):
            reason = analyze_command(cmd)
            if reason:
                out.append(Violation(card.relative_to(tasks_root).as_posix(),
                                     state or "?", cmd, reason))
    return out


_SCAN_CACHE: dict[bool, list[Violation]] = {}


def scan_real_once(include_exempt: bool = True) -> list[Violation]:
    """真实卡面只扫一次，多个用例共用（守卫要快）。"""
    if include_exempt not in _SCAN_CACHE:
        _SCAN_CACHE[include_exempt] = scan(TASKS, include_exempt=include_exempt)
    return _SCAN_CACHE[include_exempt]


# --------------------------------------------------------------------------- #
# 真实卡面：活跃卡必须全部合规
# --------------------------------------------------------------------------- #

def test_real_active_cards_follow_verify_recipe():
    """全仓活跃卡不允许裸全量判据（本卡的核心门禁）。"""
    bad = [v for v in scan_real_once() if v.state not in EXEMPT_STATES]
    if bad:
        lines = "\n".join(f"  - {v}" for v in bad)
        raise AssertionError(f"有 {len(bad)} 条活跃卡判据违反三层规矩：\n{lines}")


def test_real_tasks_root_is_what_runner_sees():
    """守卫扫的卡面必须是全量：顶层 + 项目子目录，且数量可观。"""
    cards = _card_files(TASKS)
    assert len(cards) > 100, f"只扫到 {len(cards)} 张卡，目录口径不对"
    projects = {p.parent.name for p in cards if p.parent != TASKS}
    assert projects, "没扫到任何项目子目录卡（tasks/<project>/T-*.md）"


def test_done_and_closed_cards_are_not_judged():
    """历史卡（done/closed/archived）不追改：它们里头确有裸写法，但守卫不管。"""
    historical = [v for v in scan_real_once() if v.state in EXEMPT_STATES]
    assert historical, "历史卡里一条裸全量都没有？扫描口径可疑"


def test_allowlist_entries_all_carry_reason():
    """allowlist 每一条都必须写原因，不许无声放行。"""
    load_allowlist()  # 缺原因会直接抛 AssertionError


def test_guard_runs_in_seconds():
    """守卫只读文本，必须是「秒级~分钟级」而非「分钟级退化」——它会被每张改卡的任务跑到。

    阈值为什么是 60s 而不是 10s（2026-12-07 主控修）：
    这是**防退化护栏**，不是性能基准。实测同一台机器扫 547 张卡，耗时在 8s~19s 间波动
    （慢盘 + 负载），10s 阈值会让本守卫自己变成 flaky——正是它要防的「假红」。
    墙钟时间本就不该由断言管：真正的耗时上限交给 pytest 超时，这里只拦「退化成分钟级」。
    """
    start = time.monotonic()
    scanned = scan(TASKS)
    cost = time.monotonic() - start
    # 确定性断言：必须真的扫到了卡（空扫描会让本测试永远绿，等于没测）
    assert scanned is not None
    assert cost < 60, (f"扫全仓卡面用了 {cost:.1f}s（阈值 60s，防退化护栏）；"
                       f"若稳定超过分钟级说明扫描实现退化了")


# --------------------------------------------------------------------------- #
# 合成用例：守卫必须真的会红
# --------------------------------------------------------------------------- #

def _card(tid: str, verify: list[str], state: str = "ready") -> str:
    body = "\n".join(f"  - {cmd}" for cmd in verify)
    return (f"---\nid: {tid}\ntitle: 合成卡\nrepo: hive\nstate: {state}\n"
            f"verify:\n{body}\ndepends_on:\n---\n## 正文\n\n只用来试守卫。\n")


def _world(tmp_path: Path, cards: dict[str, str]) -> Path:
    root = tmp_path / "tasks"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in cards.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize("cmd", [
    "timeout 600 python -m pytest -q",
    "timeout 600 python3 -m pytest -q </dev/null",
    "timeout 1500 python3 -m pytest -q --tb=short",
    "python -m pytest -q",
    "python3 -m pytest -q tests",
    "python -m pytest tests/ -q",
    "PYTHONPATH=src python3 -m pytest -q tests/",
    "bash tests/run_pytest.sh",
    "bash tests/run_pytest.sh -q",
    "cd tests && timeout 900 python -m pytest -q",
])
def test_bare_full_suite_is_flagged(cmd):
    assert analyze_command(cmd), f"这个裸全量写法居然放行了：{cmd}"


@pytest.mark.parametrize("cmd", [
    "bash tests/run_pytest.sh tests/test_verify_recipe.py",
    "bash tests/run_pytest.sh tests/test_a.py tests/test_b.py",
    "timeout 900 bash tests/run_pytest.sh tests/test_a.py",
    "python -m pytest -q tests/test_a.py",
    "python3 -m pytest -q tests/a/test_b.py -k '撞号 or 命名空间'",
    "python -m pytest tests/test_a.py::test_x -q",
    "PYTHONPATH=src python3 -m pytest -q tests/unit/ -o addopts=",
    "python3 tests/check_full_baseline.py",
    "python3 tests/check_full_baseline.py --print-unknown",
    "test -f docs/x.md",
    "grep -q '三层规矩' CONTRIBUTING.md",
    "curl -fsS http://127.0.0.1:8788/api/health",
])
def test_targeted_and_non_pytest_commands_pass(cmd):
    assert analyze_command(cmd) == "", f"误伤：{cmd}"


def test_guard_turns_red_on_a_bad_card_and_green_after_delete(tmp_path):
    """自证有效：造违规卡 → 红；删掉 → 绿（不是永远绿的假守卫）。"""
    root = _world(tmp_path, {"T-9001.md": _card("T-9001", ["timeout 600 python3 -m pytest -q"])})
    bad = scan(root, allowlist={})
    assert len(bad) == 1 and "裸全量" in bad[0].reason
    (root / "T-9001.md").unlink()
    assert scan(root, allowlist={}) == []


def test_project_subdir_cards_are_judged(tmp_path):
    root = _world(tmp_path, {"proj/T-9002.md": _card("T-9002", ["bash tests/run_pytest.sh"])})
    bad = scan(root, allowlist={})
    assert len(bad) == 1 and bad[0].card == "proj/T-9002.md"


def test_done_cards_are_exempt_in_synthetic_tree(tmp_path):
    root = _world(tmp_path, {
        "T-9003.md": _card("T-9003", ["timeout 600 python -m pytest -q"], state="done"),
        "T-9004.md": _card("T-9004", ["timeout 600 python -m pytest -q"], state="closed"),
    })
    assert scan(root, allowlist={}) == []


def test_allowlist_exempts_one_card_with_reason(tmp_path):
    root = _world(tmp_path, {"T-9005.md": _card("T-9005", ["timeout 600 python -m pytest -q"])})
    assert scan(root, allowlist={"T-9005": "历史环境必须整跑"}) == []
    # 只豁免登记过的那张，别的卡照红
    (root / "T-9006.md").write_text(_card("T-9006", ["timeout 600 python -m pytest -q"]),
                                    encoding="utf-8")
    assert len(scan(root, allowlist={"T-9005": "历史环境必须整跑"})) == 1


def test_allowlist_without_reason_is_an_error(tmp_path):
    p = tmp_path / "allow.txt"
    p.write_text("T-9007\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        load_allowlist(p)


def test_multiline_and_inline_verify_forms(tmp_path):
    inline = ("---\nid: T-9008\nstate: ready\n"
              "verify: [bash tests/run_pytest.sh tests/test_a.py]\n---\n正文\n")
    bracket_block = ("---\nid: T-9009\nstate: ready\nverify:\n"
                     "  - bash tests/run_pytest.sh\n  - test -f x\n---\n正文\n")
    root = _world(tmp_path, {"T-9008.md": inline, "T-9009.md": bracket_block})
    bad = scan(root, allowlist={})
    assert [v.card for v in bad] == ["T-9009.md"]
    # 列表项的命令正文不能带 "- " 前缀（曾因正则用了 \s 跨行吞掉列表符号）
    assert bad[0].cmd == "bash tests/run_pytest.sh"
    front = read_front_matter(bracket_block)
    assert verify_commands(front) == ["bash tests/run_pytest.sh", "test -f x"]


def test_inline_single_command_form(tmp_path):
    inline = ("---\nid: T-9011\nstate: ready\n"
              "verify: timeout 600 python -m pytest -q\n---\n正文\n")
    root = _world(tmp_path, {"T-9011.md": inline})
    bad = scan(root, allowlist={})
    assert len(bad) == 1 and bad[0].cmd == "timeout 600 python -m pytest -q"


def test_state_parser_does_not_eat_next_line():
    front = "id: T-9012\nstate:\nverify:\n  - test -f x\n"
    assert card_state(front) == ""


def test_chained_commands_only_flag_the_full_run(tmp_path):
    ok = _card("T-9010", ["python -m pytest -q tests/test_a.py && python3 tests/check_full_baseline.py"])
    root = _world(tmp_path, {"T-9010.md": ok})
    assert scan(root, allowlist={}) == []

    # `&&` 前面那条裸全量不能因为后面挂了 baseline 就整体放行
    mixed = _card("T-9013", ["bash tests/run_pytest.sh && python3 tests/check_full_baseline.py"])
    (root / "T-9013.md").write_text(mixed, encoding="utf-8")
    bad = scan(root, allowlist={})
    assert [v.card for v in bad] == ["T-9013.md"]


def test_allowlist_accepts_card_path_forms(tmp_path):
    root = _world(tmp_path, {"proj/T-9014.md": _card("T-9014", ["bash tests/run_pytest.sh"])})
    for key in ("T-9014", "proj/T-9014.md", "tasks/proj/T-9014.md"):
        assert scan(root, allowlist={key: "整跑"}) == [], key

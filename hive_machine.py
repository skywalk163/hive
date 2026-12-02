"""hive_machine — 机器硬条件（`machine_requirements`）的语法、解析与判定内核。

纯标准库模块：不 import hive.py、不碰 git、没有任何副作用。

为什么需要这一层（T-0600）
-------------------------
大模型训练类任务的结果物（权重 / 数据集切片 / TB 级存档）只存在于训练那台
机器上。别的机器领走之后，要么报「没有相关文件」，要么花几小时拉取，还会把
开发机的网络和存储吃光。升级前 Hive 只有软匹配：
`abilities ∪ capabilities` 不满足只降低派单优先级，`verify_requires` 也只在
机器**显式声明没有**该能力时才拦。

本模块把「机器条件」变成一个可写、可解析、可展示、可校验的一等字段：
解析（`parse_requirements`）、判定（`check_requirements`）、人话
（`describe_requirements`）、CLI 规范化（`requirements_from_flags`）。
**拦截行为**（claim 前预检、派单硬过滤）在 T-0601，不在本模块 ——
本卡只加字段与只读展示，claim / dispatch / work 三条主链路行为不变。

卡面写法（复用 `parse_card_text` 既有的 `key:` + `  - item` 列表分支）
---------------------------------------------------------------------
    machine_requirements:
      - os=linux
      - gpu>=24
      - storage=local_only
      - artifacts_on=fb98-dsh

解析结果（`parse_requirements` 的返回值）是 `dict[str, str]`，**值的首字符保留
运算符**（没有运算符就是裸值）：

    {"os": "linux", "gpu": ">=24", "storage": "local_only", "artifacts_on": "fb98-dsh"}

这样 `task list --json` 里的 `machine` 字段自己就能说清「是等于还是要大于」，
不需要再挂第二个 `ops` 字典（也符合 `parse_requirements -> dict[str, str]` 的签名）。

判定口径（两条必须记住）
-----------------------
1. **软口径**：机器没声明的键一律不拦。新字段不能把队列卡死 —— 与
   `hive_compat.missing_declared_capabilities` 的既有口径一致。
2. **两个硬例外**（必须显式匹配，否则拦）：`storage=local_only` 与
   `artifacts_on=<agent>`。它们描述的不是「本机能力」，而是「结果物在哪台机器」，
   没声明就等于没有产物可验收。
"""

from __future__ import annotations

import hashlib
import json
import re
import warnings

# ---- 白名单：doctor 与 CLI 共用同一份，绝不能在各处各写一遍 ----------------- #

# 支持的键（顺序无关，报错与展示按字母序，保证输出稳定）
MACHINE_KEYS = (
    "os",              # 操作系统：linux / freebsd / windows / darwin
    "arch",            # 架构：x86_64 / arm64 …
    "gpu",             # 有 GPU（required/none）或显存下限（>=24 按 GB 比）
    "gpu_memory_gb",   # 显存下限（GB）
    "storage",         # 存储口径：local_only = 产物不能离开本机
    "repo_present",    # 本机必须有这个代码仓的克隆
    "artifacts_on",    # 结果物只在这一台机器上（agent 名）
    "inet",            # 是否有外网
    "disk_free_gb",    # 空闲磁盘下限（GB）
)

# 这些键按数值比较，绝不按字符串比大小（"9" > "24" 是字典序陷阱）
NUMERIC_KEYS = frozenset({"gpu", "gpu_memory_gb", "disk_free_gb"})

# 布尔口径的键：支持 `=required` / `!=none` 这类「有没有」的写法
BOOLEAN_KEYS = frozenset({"gpu", "inet", "storage", "repo_present"})

# 合法的运算符。长的排前面，`!=` / `>=` 必须先于 `=` 匹配。
OPERATORS = ("!=", ">=", "=")

# 「要」/「不要」的等价写法。gpu=required 与 gpu!=none 必须完全等价。
_REQUIRED_TOKENS = frozenset(
    {"required", "present", "yes", "true", "on", "1", "y", "是", "有"})
_ABSENT_TOKENS = frozenset(
    {"none", "absent", "no", "false", "off", "0", "n", "无", "没有", ""})

_NUM_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)")

_MISSING = object()   # 「机器没声明这个键」的哨兵，与「声明为空」区分开


class MachineError(ValueError):
    """`machine_requirements` 语法错误（未知键 / 缺值 / 运算符不认识）。"""


class MachineWarning(UserWarning):
    """可以继续、但必须让人看见的问题（目前只有重复键）。"""


# --------------------------------------------------------------------------- #
# 语法层
# --------------------------------------------------------------------------- #

def _norm_key(key: str) -> str:
    """键归一：大小写、空格、连字符都不算数（`GPU-Memory-GB` → `gpu_memory_gb`）。"""
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


def _legal_keys_text() -> str:
    return "、".join(MACHINE_KEYS)


def _expand(raw) -> list[str]:
    """把卡面原值摊平成条目列表：容忍 None / 单个字符串 / 逗号串。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    try:
        items = list(raw)
    except TypeError as exc:  # pragma: no cover - 卡面被写坏成数字之类的怪形状
        raise MachineError(
            f"machine_requirements 必须是 list[str]，拿到 {type(raw).__name__}") from exc
    entries: list[str] = []
    for item in items:
        # 一行里塞了多个条件（`os=linux, gpu>=24`）也认：逗号不可能是合法取值的一部分
        for piece in str(item).split(","):
            piece = piece.strip()
            if piece:
                entries.append(piece)
    return entries


def split_operator(spec: str) -> tuple[str, str]:
    """把 `">=24"` / `"!=none"` / `"linux"` 拆成 (运算符, 值)，缺省运算符是 `=`。"""
    s = str(spec).strip()
    for op in OPERATORS:
        if s.startswith(op):
            return op, s[len(op):].strip()
    return "=", s


def _split_entry(entry: str) -> tuple[str, str]:
    """把 `key>=value` 拆成 (归一后的键, "运算符+值")。"""
    for op in OPERATORS:
        idx = entry.find(op)
        if idx > 0:                     # idx == 0 说明这一条没有键名
            key = _norm_key(entry[:idx])
            value = entry[idx + len(op):].strip()
            return key, f"{op}{value}" if op != "=" else value
    # 没有运算符：`- gpu` 这种裸键按「必须有」处理，`--machine gpu` 才不会白写
    return _norm_key(entry), "required"


def parse_requirements(raw, *, on_warning=None) -> dict[str, str]:
    """解析卡面 `machine_requirements` → `{key: "运算符+值"}`。

    - 未知键 → `MachineError`，错误信息里列出**全部**合法键；
    - 重复键 → 以最后一次为准，并给一条 `MachineWarning`（可传 `on_warning`
      收集起来由 CLI/doctor 打印，不传就走标准 `warnings` 通道）；
    - 空值（`os=`）→ `MachineError`：写了一半的条件比没写更危险。
    """
    req: dict[str, str] = {}
    for entry in _expand(raw):
        key, spec = _split_entry(entry)
        if key not in MACHINE_KEYS:
            raise MachineError(
                f"未知的机器条件键 {key!r}（原文 {entry!r}）；"
                f"合法键：{_legal_keys_text()}")
        op, value = split_operator(spec)
        if not value:
            raise MachineError(
                f"机器条件 {entry!r} 缺少取值；写法：key=value / key>=value / key!=value")
        if key in req:
            msg = (f"机器条件重复声明 {key!r}（{req[key]!r} → {spec!r}），以最后一次为准")
            if on_warning is not None:
                on_warning(msg)
            else:
                warnings.warn(msg, MachineWarning, stacklevel=2)
        req[key] = spec
    return req


def try_parse_requirements(raw) -> dict[str, str]:
    """宽松版：解析失败返回 `{}`（只给展示/列表这类**不能因坏卡崩掉**的路径用）。

    严格校验归 `doctor`，那里会把卡号与原文一起报出来。
    """
    try:
        return parse_requirements(raw)
    except MachineError:
        return {}


def requirements_from_flags(flags) -> list[str]:
    """CLI `--machine` 参数 → 卡面条目的规范化（去重、去空格、校验键名）。

    接受三种写法，可混用：

        --machine os=linux --machine gpu>=24      # 重复传参
        --machine "os=linux,gpu>=24"              # 一次逗号串
        --machine gpu                             # 裸键 = 必须有该能力

    未知键直接抛 `MachineError`：出题人写错键名，应该在**建卡时**就报错，
    而不是等某台机器领走之后才发现条件从来没生效。

    同一个键传了多次按「最后一次为准」静默覆盖（脚本拼参数时的常规用法），
    不升级成 warning —— 卡面条目重复才值得警告，见 `parse_requirements`。
    """
    req = parse_requirements(flags, on_warning=lambda _msg: None)
    return [_canonical_entry(k, v) for k, v in req.items()]


def local_artifacts_flags(agent: str) -> list[str]:
    """`--local-artifacts <agent>` → 两条卡面条目（行为在 T-0602 接，这里只落解析）。

    `storage=local_only` 描述「产物不能离开本机」，`artifacts_on` 指定「是哪台
    本机」；两者同时出现时判定以 `artifacts_on` 为准。
    """
    name = str(agent or "").strip()
    if not name:
        raise MachineError("--local-artifacts 需要一个 agent 名")
    return ["storage=local_only", f"artifacts_on={name}"]


def _canonical_entry(key: str, spec: str) -> str:
    op, _value = split_operator(spec)
    return f"{key}{spec}" if op != "=" else f"{key}={spec}"


# --------------------------------------------------------------------------- #
# 机器声明读取
# --------------------------------------------------------------------------- #

def _agent_name(agent: dict) -> str:
    for k in ("name", "agent", "id"):
        v = str((agent or {}).get(k) or "").strip()
        if v:
            return v
    return ""


def _declared(agent: dict, key: str):
    """这台机器对某个键的声明值；没声明返回 `_MISSING`。

    查找顺序（前者优先）：
      1. `agent["machine"]` 字典（显式机器档案，T-0601 之后的主入口）；
      2. `agent` 顶层同名键（`os` / `arch` / `gpu` …）与 `repos`（给 `repo_present`）；
      3. `abilities` / `capabilities` 里的标签：`os=linux`、`os:linux`、裸 `gpu`。
    """
    if not isinstance(agent, dict):
        return _MISSING

    machine = agent.get("machine")
    if isinstance(machine, dict):
        for k, v in machine.items():
            if _norm_key(k) == key:
                return v

    if key == "repo_present":
        repos = agent.get("repos")
        if isinstance(repos, dict) and repos:
            return repos

    if key in agent:
        v = agent.get(key)
        if v not in (None, ""):
            return v

    for bucket in ("abilities", "capabilities", "caps"):
        for item in agent.get(bucket) or []:
            s = str(item).strip()
            if not s:
                continue
            if _norm_key(s) == key:
                return True
            for sep in ("=", ":"):
                if sep in s:
                    k, v = s.split(sep, 1)
                    if _norm_key(k) == key and v.strip():
                        return v.strip()
    return _MISSING


def machine_digest(agent: dict) -> str:
    """机器声明的稳定指纹（T-0601 的 store 二次复核要用）。

    只取白名单键的声明值，与字典插入顺序无关；同一份声明的两次计算结果必须
    相同，声明一改就必须不同。
    """
    items: dict[str, object] = {}
    for key in MACHINE_KEYS:
        value = _declared(agent, key)
        if value is _MISSING:
            continue
        if isinstance(value, dict):
            items[key] = dict(sorted((str(k), str(v)) for k, v in value.items()))
        elif isinstance(value, (list, tuple, set)):
            items[key] = sorted(str(x) for x in value)
        elif isinstance(value, bool):
            items[key] = value
        else:
            items[key] = str(value).strip().lower()
    blob = json.dumps(items, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 判定层
# --------------------------------------------------------------------------- #

def _text(value) -> str:
    return str(value).strip().lower()


def _is_absent(value) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (list, tuple, dict, set)):
        return not value
    return _text(value) in _ABSENT_TOKENS


def _number(value):
    """取数值：`24` / `"24"` / `"24GB"` / `"48 gb"` 都认；认不出返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = _NUM_RE.match(str(value))
    return float(m.group(1)) if m else None


def _repo_names(value) -> set[str]:
    if isinstance(value, dict):
        return {_text(k) for k in value}
    if isinstance(value, (list, tuple, set)):
        return {_text(x) for x in value}
    if value is True or value is _MISSING:
        return set()
    return {_text(value)}


def _same(key: str, declared, expected) -> bool:
    """相等比较：数值键两端都能解析成数字时按数值比，其余按忽略大小写的字符串比。"""
    if key in NUMERIC_KEYS:
        a, b = _number(declared), _number(expected)
        if a is not None and b is not None:
            return a == b
    return _text(declared) == _text(expected)


def _satisfies(key: str, declared, op: str, expected: str) -> bool:
    if key == "repo_present" and op == "=":
        return _text(expected) in _repo_names(declared)
    if op == ">=":
        have, need = _number(declared), _number(expected)
        # 有一端不是数字就没法比，按软口径放行：条件写坏了不该把队列卡死，
        # 由 doctor 去报语法问题。
        return True if (have is None or need is None) else have >= need
    if op == "!=":
        if _text(expected) in _ABSENT_TOKENS:
            return not _is_absent(declared)
        return not _same(key, declared, expected)
    # op == "="
    if _text(expected) in _REQUIRED_TOKENS:
        return not _is_absent(declared)
    if _text(expected) in _ABSENT_TOKENS:
        return _is_absent(declared)
    return _same(key, declared, expected)


def _reason(key: str, spec: str, declared) -> str:
    op, expected = split_operator(spec)
    if declared is _MISSING:
        return f"{key}{op}{expected} 不满足：本机未声明 {key}"
    if key == "repo_present":
        return f"本机没有代码仓 {expected}（repo_present）"
    return f"{key}{op}{expected} 不满足：本机声明 {key}={declared}"


def check_requirements(agent: dict, req: dict) -> tuple[bool, list[str]]:
    """卡面机器条件 vs 本机声明 → `(ok, reasons)`。

    口径（与 `verify_requires` 的软过滤一致，避免新字段把队列卡死）：
      - 机器**没声明**的键 → 不拦；
      - `artifacts_on=<agent>` → 只有该 agent 能领（硬）；
      - `storage=local_only` → 本机要么就是 `artifacts_on` 指定的那台，要么自己
        声明了 `storage: local_only`（硬）；
      - `gpu>=24` 这类按**数值**比，不接受字符串比大小。

    reasons 非空即不可领；文案里带齐「卡面要求什么 / 本机声明什么」，便于
    看板与 skip 日志归因。
    """
    req = req or {}
    artifacts_on = str(req.get("artifacts_on") or "").strip()
    name = _agent_name(agent)
    reasons: list[str] = []

    if artifacts_on and _text(artifacts_on) != _text(name):
        reasons.append(
            f"artifacts_on={artifacts_on}：结果物只在那台机器上，"
            f"本机是 {name or '未命名 agent'}")

    for key, spec in req.items():
        if key == "artifacts_on":
            continue
        op, expected = split_operator(spec)

        if key == "storage" and _text(expected) == "local_only":
            if artifacts_on:
                continue      # 两者同时出现时以 artifacts_on 为准（T-0602 文档口径）
            declared = _declared(agent, key)
            if declared is _MISSING or _text(declared) != "local_only":
                reasons.append(
                    "storage=local_only：本机未声明 storage=local_only"
                    "（产物不能离开原机器）")
            continue

        declared = _declared(agent, key)
        if declared is _MISSING:
            continue          # 软口径：没声明 = 不拦
        if not _satisfies(key, declared, op, expected):
            reasons.append(_reason(key, spec, declared))

    # 去重保序：同一个原因只报一次（storage / artifacts_on 两条路径会撞车）
    return (not reasons), list(dict.fromkeys(reasons))


# --------------------------------------------------------------------------- #
# 展示层
# --------------------------------------------------------------------------- #

def _describe_one(key: str, spec: str) -> str:
    op, value = split_operator(spec)
    absent = _text(value) in _ABSENT_TOKENS
    required = _text(value) in _REQUIRED_TOKENS

    if key == "artifacts_on":
        return f"仅 {value}"
    if key == "storage":
        if _text(value) == "local_only":
            return "产物须留在原机器（storage=local_only）"
        return f"需 storage={value}"
    if key == "os":
        return f"需系统 {value}" if op == "=" else f"需 os{op}{value}"
    if key == "arch":
        return f"需架构 {value}" if op == "=" else f"需架构{op}{value}"
    if key == "gpu":
        if op == ">=":
            return f"需 GPU ≥{value}GB"
        if required:
            return "需本机有 GPU"
        if absent:
            return "需本机无 GPU（纯 CPU）" if op == "=" else "需本机有 GPU"
        return f"需 GPU 非 {value}" if op == "!=" else f"需 GPU={value}"
    if key == "gpu_memory_gb":
        return f"需显存 ≥{value}GB" if op == ">=" else f"需显存 {value}GB"
    if key == "disk_free_gb":
        return f"需空闲磁盘 ≥{value}GB" if op == ">=" else f"需空闲磁盘 {value}GB"
    if key == "repo_present":
        return f"需本机有代码仓 {value}"
    if key == "inet":
        if required:
            return "需外网"
        if absent:
            return "需内网（无外网）"
        return f"需 inet={value}"
    return f"需 {key}{op}{value}"


def describe_requirements(req: dict) -> str:
    """一句人话，给 `task list` / `hive prompt` / 看板用。

    例：`仅 fb98-dsh；需 GPU ≥24GB`。无字段返回空串（调用方据此整段省略，
    保证老卡的输出逐字节不变）。
    """
    if not req:
        return ""
    parts = []
    # 固定顺序：先说「在哪台机器」，再说系统和硬件，最后是仓/网络
    ordered = [k for k in ("artifacts_on", "storage", "os", "arch", "gpu",
                           "gpu_memory_gb", "disk_free_gb", "repo_present",
                           "inet") if k in req]
    ordered += [k for k in req if k not in ordered]
    for key in ordered:
        parts.append(_describe_one(key, req[key]))
    return "；".join(parts)

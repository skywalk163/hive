#!/usr/bin/env bash
# hive_round_new.sh —— 一键开新一轮协调仓（轮次制，T-0770）
#
# 背景：单个协调仓的 .git 会随任务数线性膨胀（分支/提交/广播都只增不减）。
# 到一定规模后，与其继续给旧仓止血，不如「封存旧轮 → 新开一轮」，让历史归零。
#
# 本脚本只做三件事：
#   1. 用 `hive init` 建新一轮的协调仓（幂等：目录已是 git 仓就跳过）；
#   2. 从上一轮仓复制 `agents/*.json`，并把写死在里面的旧轮路径改到新轮（其余字段原样，
#      由人工核对 host / machine 相关字段）；
#   3. 打印必须人工做的事（Gitea 建仓、分支保护、repo-bindings 重扫）。
#
# 刻意不做的事：不建 Gitea 仓库、不改分支保护、不扫 repo-bindings、不删旧轮。

set -euo pipefail

usage() {
    cat <<'EOF'
用法:
  scripts/hive_round_new.sh --num <轮次号> --remote <新仓 git 远端> [--from <上一轮仓>] [--dir <新轮目录>] [--dry-run]

必填:
  --num N        轮次号（正整数，如 2 → 目录 round2）
  --remote URL   新协调仓的 git 远端（Gitea 上要先建好空仓）

可选:
  --from DIR     上一轮协调仓目录（用于继承 agents/*.json；缺省则跳过继承）
  --dir DIR      新轮目录（缺省：./round<N>）
  --dry-run      只打印将执行的命令，不建目录、不 push
  -h, --help     显示本帮助

例:
  scripts/hive_round_new.sh --num 2 \
      --remote http://gitea.example.com/skywalk/hive-round2.git \
      --from ~/hive
EOF
}

die() { echo "错误: $*" >&2; exit 1; }

NUM=""
REMOTE=""
FROM=""
DEST=""
DRY_RUN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --num)      [ "$#" -ge 2 ] || die "--num 需要值";    NUM="$2"; shift 2 ;;
        --remote)   [ "$#" -ge 2 ] || die "--remote 需要值"; REMOTE="$2"; shift 2 ;;
        --from)     [ "$#" -ge 2 ] || die "--from 需要值";   FROM="$2"; shift 2 ;;
        --dir)      [ "$#" -ge 2 ] || die "--dir 需要值";    DEST="$2"; shift 2 ;;
        --dry-run)  DRY_RUN=1; shift ;;
        -h|--help)  usage; exit 0 ;;
        *)          usage >&2; die "未知参数: $1" ;;
    esac
done

[ -n "$NUM" ] || { usage >&2; die "--num 必填"; }
[ -n "$REMOTE" ] || { usage >&2; die "--remote 必填"; }
case "$NUM" in
    ''|*[!0-9]*) die "--num 必须是正整数，收到: $NUM" ;;
esac

# hive.py 与本脚本同仓：scripts/ 的上一级
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HIVE_PY="${SCRIPT_DIR}/../hive.py"
[ -f "$HIVE_PY" ] || die "找不到 hive.py（期望在 ${SCRIPT_DIR}/../hive.py）"

if command -v python3 >/dev/null 2>&1; then
    PY=python3
elif command -v python >/dev/null 2>&1; then
    PY=python
else
    die "找不到 python3 / python"
fi

DEST="${DEST:-round${NUM}}"

run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[dry-run] $*"
    else
        echo "+ $*"
        "$@"
    fi
}

echo "== 第 ${NUM} 轮协调仓 =="
echo "目录: ${DEST}"
echo "远端: ${REMOTE}"
[ -n "$FROM" ] && echo "继承: ${FROM}/agents"

# 1) 建仓（幂等）
if [ -d "${DEST}/.git" ]; then
    echo "-- ${DEST} 已是 git 仓，跳过 init（幂等）"
else
    if [ -e "${DEST}" ] && [ -n "$(ls -A "${DEST}" 2>/dev/null || true)" ]; then
        die "${DEST} 已存在且非空、又不是 git 仓；换个 --dir 或先人工清理"
    fi
    run "$PY" "$HIVE_PY" --dir "$DEST" init --remote "$REMOTE"
fi

# 2) 继承 agents 登记（只改旧轮路径，其余原样）
if [ -n "$FROM" ] && [ -d "${FROM}/agents" ]; then
    shopt -s nullglob
    agents=("${FROM}/agents"/*.json)
    shopt -u nullglob
    if [ "${#agents[@]}" -eq 0 ]; then
        echo "-- 上一轮没有 agents/*.json，跳过继承"
    else
        if [ "$DRY_RUN" -eq 1 ]; then
            echo "[dry-run] 复制 ${#agents[@]} 份 agent 配置: ${agents[*]}"
        else
            mkdir -p "${DEST}/agents"
            for f in "${agents[@]}"; do
                cp -f "$f" "${DEST}/agents/"
            done
            # 旧轮路径 → 新轮路径（只替换字符串，不动任何字段语义）
            OLD_ABS="$(cd "$FROM" && pwd)"
            NEW_ABS="$(cd "$DEST" && pwd)"
            "$PY" - "$OLD_ABS" "$NEW_ABS" "${DEST}/agents" <<'PYEOF'
import json, pathlib, sys

old, new, adir = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
for p in sorted(adir.glob("*.json")):
    data = json.loads(p.read_text(encoding="utf-8"))
    changed = False
    for key in ("worktrees",):
        val = data.get(key)
        if isinstance(val, str) and old and old in val:
            data[key] = val.replace(old, new)
            changed = True
    repos = data.get("repos")
    if isinstance(repos, dict):
        for name, val in list(repos.items()):
            if isinstance(val, str) and old and old in val:
                repos[name] = val.replace(old, new)
                changed = True
    if changed:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
        print(f"   已改写 {p.name} 里的旧轮路径")
PYEOF
            echo "-- 已继承 ${#agents[@]} 份 agent 配置（路径已改写到新轮）"
        fi
    fi
fi

# 3) 人工事项（脚本不代做）
cat <<EOF

== 还需要人工完成的（脚本故意不自动做）==
1. 在 Gitea/GitLab 上建空仓，并与 --remote 一致：
     ${REMOTE}
2. 给新仓加分支保护（至少这三类，防误删/防 force push）：
     task/*   claim/*   res/*
3. 核对 agents/*.json 里的机器字段（本脚本只改路径，不猜机器）：
     host / capabilities / needs / worktrees
4. 重扫本机代码仓绑定（各机器各自跑）：
     $PY $HIVE_PY --dir ${DEST} repo scan
     # 或显式登记：repo remember --host <host> --repo <name>=<path>
5. 确认上一轮仓没有在飞卡后，把它设为只读（见 docs/轮次制操作手册.md）

== 当前状态 ==
$([ "$DRY_RUN" -eq 1 ] && echo "dry-run：以上命令都没有真正执行" || echo "新轮目录已就绪：${DEST}")
EOF

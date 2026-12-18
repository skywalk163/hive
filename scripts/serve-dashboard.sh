#!/bin/sh
# 启动蜂巢看板：后台定时把 `hive status --json` 落到 dashboard/status.json，
# 前台运行 dashboard/serve.py。刷新失败时保留上一份状态，不覆盖。
#
#   ./scripts/serve-dashboard.sh            # 默认 127.0.0.1:8787，20 秒刷新
#   PORT=8799 INTERVAL=10 ./scripts/serve-dashboard.sh   # 8799 是测试/冒烟端口
#   HIVE_DIR=/path/to/hive PORT=8787 ./scripts/serve-dashboard.sh
set -u

DIR="$(cd "$(dirname "$0")/.." && pwd)"
HIVE="${HIVE_DIR:-$DIR}"
# 关键：下面 refresh() 会调 `hive status`，而 hive 入口有「按需自愈」——
# 不关掉的话，看板刷新自己会再拉起一个看板（端口打架、进程越滚越多）。
export HIVE_DASH_AUTOSTART=0
# 端口来源只有一个：PORT（服务脚本会传下来），其次 HIVE_DASHBOARD_PORT，最后 8787。
# 默认值与 serve.py / hive.py 一样来自 hive_ports.py；完整规划见
# docs/端口与服务规划.md。不要在这里写第二套默认值。
PORT="${PORT:-${HIVE_DASHBOARD_PORT:-8787}}"
# 绑定地址：默认 0.0.0.0（局域网可访问）。收回本机：HIVE_DASHBOARD_HOST=127.0.0.1
HOST="${HIVE_DASHBOARD_HOST:-0.0.0.0}"
# 20s 节拍保留（T-0354 只在「序号变了」时才真正重写快照，节拍本身不改）。
# T-0799：节拍到了也**不一定** fork status —— 先比本地事件水位，没事件就只 touch
# 心跳，status 内部那 ~22 个 git 一个都不起。水位判据见 watermark()。
INTERVAL="${INTERVAL:-20}"
# 快照后端开关（T-1063）：cli=每轮 fork `hive status`（默认，兼容旧行为）；
# db=直读 store + Git 卡面组装同一份快照（~1s，不 fork status，失败回退 cli）。
SNAPSHOT_BACKEND="${HIVE_DASH_SNAPSHOT_BACKEND:-cli}"
# 保底强制刷新：连续跳过这么多拍后无条件跑一次 status，防水位机制自身出错时把
# 看板永久冻住。HIVE_DASH_FORCE_EVERY=1 等于退回「每拍都 fork」的旧行为。
FORCE_EVERY="${HIVE_DASH_FORCE_EVERY:-10}"
DASH="$DIR/dashboard"
STATUS="$DASH/status.json"
# 刷新循环心跳：每次 tick 都 touch，即使快照内容没变。serve.py 的
# X-Refresh-Mtime 读它，用来区分「集群安静、快照没变」和「刷新循环真的停摆了」。
# 名字带 .tmp 是刻意的：命中 .gitignore 里已有的 `dashboard/status.json.tmp*`，
# 不给协调仓留未跟踪垃圾（.gitignore 不在本卡 paths，不能去加规则）。
STAMP="$STATUS.tmp.refresh"
# CI_REPOS 留空 = 不拉 CI 状态（CI 环境下强烈建议留空：ci-check.sh 要访问内网
# Gitea，公网 runner 上连不通会白等一轮超时，把看板启动拖到超时）。
CI_REPOS="${CI_REPOS-skywalk/hive}"
CI_EVERY="${CI_EVERY:-6}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 not found" >&2
    exit 1
fi

mkdir -p "$DASH"

# --- THROTTLE FUNCTIONS BEGIN ---
# tests/test_dashboard_hlsa.py 会把这一段原样抠进临时沙箱单独跑（不启服务、不连网），
# 用它证明「序号与内容都没变 → status.json 一个字节不写、只更新心跳」。改这一段时
# 保持自包含：只用 $HIVE / $DASH / $STATUS / $STAMP 与 POSIX sh 工具。
# 一份状态 JSON 里的 LSDB 序号（sync_health.lsdb_seq）。
# 旧后端没有 sync_health → 输出空串，调用方据此退回「每拍都写」的旧行为。
# 用 python3 取值而不是 grep/awk：字段顺序、嵌套、转义都不该由 sed 猜。
status_seq() {
    [ -f "$1" ] || return 0
    python3 - "$1" <<'PY' 2>/dev/null
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8-sig") as fh:
        data = json.load(fh)
except Exception:                     # 半截文件 / 非 JSON：当作没有序号
    raise SystemExit(0)
health = data.get("sync_health") if isinstance(data, dict) else None
if isinstance(health, dict) and not health.get("degraded"):
    seq = health.get("lsdb_seq", health.get("seq"))
    if isinstance(seq, int) and seq >= 0:
        print(seq)
PY
}

# 一份状态 JSON 的内容指纹（tasks 数组规范化后哈希）。
# T-0384：lsdb_seq 只是集群对账轮次，不随本地 close/改卡前进。只比 seq 会把看板
# 永久冻在旧卡面（实测 T-0384 已 done 两小时，面板还显示 running/租约过期）。
# 每行自带一份 sync_health 副本（含每拍变化的 last_sync_ts 等），必须剔掉再哈希，
# 否则指纹每拍都变，节流等于没有。
status_sig() {
    [ -f "$1" ] || return 0
    python3 - "$1" <<'PY' 2>/dev/null
import hashlib
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8-sig") as fh:
        data = json.load(fh)
except Exception:
    raise SystemExit(0)
if isinstance(data, dict):
    tasks, board = data.get("tasks"), data.get("board")
else:
    tasks, board = data, None
if not isinstance(tasks, list):
    tasks = []
rows = [{k: v for k, v in t.items() if k != "sync_health"}
        if isinstance(t, dict) else t for t in tasks]
try:
    packed = json.dumps([rows, board], ensure_ascii=False, sort_keys=True,
                        default=str)
except Exception:
    raise SystemExit(0)
print(hashlib.sha256(packed.encode("utf-8")).hexdigest()[:12])
PY
}

# 一趟同时判「序号+内容指纹」是否都相同（db 后端节流用，省 3 个 python 进程）。
# 语义与 status_seq / status_sig 完全一致；任一读不出/解析失败都按「不同」返回 0。
status_same() {
    [ -s "$1" ] && [ -s "$2" ] || { echo 0; return 0; }
    python3 - "$1" "$2" <<'PY' 2>/dev/null || echo 0
import hashlib
import json
import sys

def load(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:
        return None

def seq_of(data):
    health = data.get("sync_health") if isinstance(data, dict) else None
    if isinstance(health, dict) and not health.get("degraded"):
        seq = health.get("lsdb_seq", health.get("seq"))
        if isinstance(seq, int) and seq >= 0:
            return str(seq)
    return ""

def sig_of(data):
    if isinstance(data, dict):
        tasks, board = data.get("tasks"), data.get("board")
    else:
        tasks, board = data, None
    if not isinstance(tasks, list):
        tasks = []
    rows = [{k: v for k, v in t.items() if k != "sync_health"}
            if isinstance(t, dict) else t for t in tasks]
    try:
        packed = json.dumps([rows, board], ensure_ascii=False, sort_keys=True,
                            default=str)
    except Exception:
        return ""
    return hashlib.sha256(packed.encode("utf-8")).hexdigest()[:12]

old, new = load(sys.argv[1]), load(sys.argv[2])
if old is None or new is None:
    print(0)
else:
    ns, os_ = seq_of(new), seq_of(old)
    print(1 if ns and ns == os_ and sig_of(new) and sig_of(old) == sig_of(new) else 0)
PY
}

# 节拍抖动：±20% jitter（H-LSA §4 第 6 道闸）。多机看板同时整点落盘会打满磁盘，
# 抖动把它们的写窗口错开；下限 1s，别让 INTERVAL=1 变成忙等。
jitter_seconds() {
    python3 - "$1" <<'PY' 2>/dev/null || printf '%s' "$1"
import random
import sys

try:
    base = float(sys.argv[1])
except (IndexError, ValueError):
    base = 20.0
spread = base * 0.2
print(max(1.0, base + random.uniform(-spread, spread)))
PY
}

# 上次真正渲染快照时记下的水位（与心跳同名前缀，命中 .gitignore 的
# `dashboard/status.json.tmp*`，不给协调仓留未跟踪垃圾）。
WMARK="$STAMP.wm"

# 事件水位：一次极廉价的本地读取，**不碰 git、不联网**。
# 三个来源，任何一个前进都算「有新事件」：
#   1) 协调仓 git 内部目录里的同步记账 hive_sync_state.json（lsdb_seq，T-0353/T2）；
#   2) 本地 main / HEAD 提交号（claim / res / close / land 都会推进它）；
#   3) P2 store（SQLite）的 meta.last_seq（store 后端的 claim/res/close 事件序号）。
# 读不出（不是 git 仓 / 残缺部署 / 旧目录布局）→ 打印空串：调用方退回「每拍都 fork」，
# 宁可多跑一轮 status，也不能把看板冻在旧卡面上。
watermark() {
    python3 - "$HIVE" "${HIVE_STATE:-$HOME/.hive}" <<'PY' 2>/dev/null
import json
import os
import sqlite3
import sys

repo, state = sys.argv[1], sys.argv[2]

# git 内部目录：普通仓是 .git/，linked worktree 是 .git 里的一行 "gitdir: ..."。
# 与 `git rev-parse --absolute-git-dir` 的口径一致（SyncThrottle 就落在那里）。
gitdir = os.path.join(repo, ".git")
if os.path.isfile(gitdir):
    try:
        with open(gitdir, encoding="utf-8") as fh:
            line = fh.readline().strip()
    except OSError:
        line = ""
    if line.startswith("gitdir:"):
        target = line.split(":", 1)[1].strip()
        gitdir = target if os.path.isabs(target) else os.path.join(repo, target)
if not os.path.isdir(gitdir):
    raise SystemExit(0)

parts = []
try:
    with open(os.path.join(gitdir, "hive_sync_state.json"),
              encoding="utf-8") as fh:
        stated = json.load(fh)
    if isinstance(stated, dict):
        parts.append("s=%s" % stated.get("lsdb_seq", ""))
except (OSError, ValueError):
    pass
for name in ("refs/heads/main", "HEAD"):
    try:
        with open(os.path.join(gitdir, name), encoding="utf-8") as fh:
            parts.append("%s=%s" % (name[0], fh.read().strip()))
    except OSError:
        pass
for db in (os.path.join(state, "cluster", "hive.db"),
           os.path.join(state, "hive.db")):
    if not os.path.isfile(db):
        continue
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=1.0)
        try:
            row = con.execute(
                "select value from meta where key='last_seq'").fetchone()
        finally:
            con.close()
        parts.append("d=%s" % (row[0] if row else ""))
    except sqlite3.Error:              # 缺表 / 被锁 / 旧库：这一项缺席即可
        pass
    break
print(";".join(parts))
PY
}

refresh() {
    # T-0799 事件闸：fork **之前**先比水位。status 一轮内部要起 ~22 个 git，
    # T-0354 的落盘节流只在它**跑完之后**才判「序号没变就别 mv」——fork 白省。
    force_every="${FORCE_EVERY:-10}"
    case "$force_every" in
        "" | *[!0-9]*) force_every=10 ;;
    esac
    [ "$force_every" -lt 1 ] && force_every=1
    skipped="${SKIP_TICKS:-0}"
    wm="$(watermark)"
    last_wm=""
    if [ -f "$WMARK" ]; then
        IFS= read -r last_wm <"$WMARK" 2>/dev/null || true
    fi
    if [ -n "$wm" ] && [ "$wm" = "$last_wm" ] && [ -s "$STATUS" ] \
        && [ "$skipped" -lt $((force_every - 1)) ]; then
        # 水位没动 = 没有新 claim/res/close/对账 → 不 fork，只留心跳证据。
        SKIP_TICKS=$((skipped + 1))
        : >"$STAMP" 2>/dev/null || true
        return 0
    fi
    # tmp 名带 $$：多个实例（历史上真出现过）共用一个 status.json.tmp 时会互相踩——
    # A 写完、B 的失败分支把它 rm 掉、A 再去 mv 就报「stat 失败: 没有那个文件或目录」，
    # 这种错误会以每秒上百行的速度灌进日志（实测灌到 338MB）。各写各的 tmp 就没有竞争。
    tmp="$STATUS.tmp.$$"
    snap_backend="${HIVE_DASH_SNAPSHOT_BACKEND:-cli}"
    used_db=0
    db_same=""
    if [ "$snap_backend" = "db" ]; then
        # T-1063：db 后端直读 store 组装快照（~1s，不 fork hive status）；
        # 生成失败自动回退 fork status，并把告警留在 status.err。
        if python3 "$DASH/serve.py" --snapshot-db-out "$tmp" --hive-dir "$HIVE" 2>>"$DASH/status.err"; then
            used_db=1
            # db 幂等：稳态 tick 字节级相同，先 cmp 走掉最热的节流判断；
            # 否则一趟 status_same 比序号+指纹（等价 4 次 status_seq/status_sig）。
            if [ -s "$STATUS" ] && cmp -s "$STATUS" "$tmp"; then
                db_same=1
            else
                db_same="$(status_same "$STATUS" "$tmp")"
            fi
        else
            rm -f "$tmp"
            echo "[hive-dashboard] db 快照生成失败，回退 hive status" >>"$DASH/status.err" 2>/dev/null || true
            if ! python3 "$HIVE/hive.py" --dir "$HIVE" status --json --sync-health >"$tmp" 2>>"$DASH/status.err"; then
                rm -f "$tmp"
                return 0
            fi
        fi
    elif ! python3 "$HIVE/hive.py" --dir "$HIVE" status --json --sync-health >"$tmp" 2>"$DASH/status.err"; then
        rm -f "$tmp"
        return 0
    fi
    if [ "$db_same" = "1" ]; then
        rm -f "$tmp"
    else
        new_seq="$(status_seq "$tmp")"
        old_seq="$(status_seq "$STATUS")"
        new_sig="$(status_sig "$tmp")"
        old_sig="$(status_sig "$STATUS")"
        if [ -n "$new_seq" ] && [ -n "$new_sig" ] && [ -s "$STATUS" ] \
            && [ "$new_seq" = "$old_seq" ] && [ "$new_sig" = "$old_sig" ]; then
            # 落盘节流（T-0354 §3 + T-0384）：序号与内容都没变 = 卡面等价，不重写
            # status.json，只 touch 心跳。省掉 20s 一次的全量序列化与整份落盘。
            rm -f "$tmp"
        else
            # 序号或内容变了 / 首次 / 旧后端没有序号：整份替换（宁可多写也不漏变化）。
            mv -f "$tmp" "$STATUS" 2>/dev/null || rm -f "$tmp"
        fi
    fi
    # 记下本次真正渲染时的水位：status 自己可能推进同步记账，所以**跑完再读**，
    # 否则下一拍会把「自己造成的位移」当成新事件，白 fork 一次。
    # db 后端只读（不写节流状态/不跑自愈），水位没变，直接沿用开头读到的值。
    SKIP_TICKS=0
    if [ "$used_db" = "1" ]; then
        wm_after="$wm"
    else
        wm_after="$(watermark)"
    fi
    if [ -n "$wm_after" ]; then
        printf '%s\n' "$wm_after" >"$WMARK" 2>/dev/null || true
    else
        rm -f "$WMARK" 2>/dev/null || true
    fi
    # 心跳独立于快照内容：刷新循环活着就要留下证据（serve.py 用它判「停摆」）。
    : >"$STAMP" 2>/dev/null || true
}
# --- THROTTLE FUNCTIONS END ---

# 顺手刷新 CI 状态到 ci.json（需要 Gitea 凭证，失败保留旧文件）
refresh_ci() {
    if CI_OUT="$DASH/ci.json.tmp" CI_REPOS="$CI_REPOS" "$DIR/scripts/ci-check.sh" >/dev/null 2>&1; then
        mv "$DASH/ci.json.tmp" "$DASH/ci.json"
    else
        rm -f "$DASH/ci.json.tmp"
    fi
}

# T-0799：连续跳过 fork 的拍数（保底强制的计数；进程内有效，重启从 0 起算）。
SKIP_TICKS=0
refresh || true
# 先让 serve.py 能起来，再补 CI 状态：ci-check.sh 最长要 15s（python 的 urlopen
# timeout），放在 serve.py 启动之前会把"服务就绪"拖过 dashboard-service.sh 的等待窗口。
[ -n "$CI_REPOS" ] && refresh_ci || true

# --- 单实例闸 ------------------------------------------------------------ #
# 同一端口只允许一份刷新循环。历史上 restart 漏掉的孤儿循环会一直抢写
# status.json，还会和别的 hive 进程抢 git index.lock（陈旧锁的来源之一）。
STATE_DIR="${HIVE_STATE:-$HOME/.hive}"
RUN_DIR="$STATE_DIR/run"
LOCK_DIR="$RUN_DIR/dashboard.$PORT.lock"
mkdir -p "$RUN_DIR" 2>/dev/null || true
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    OLD_PID="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        echo "本端口($PORT)已有一份刷新循环在跑（pid=$OLD_PID），本实例退出" >&2
        exit 0
    fi
    # 陈旧锁（上个实例被 SIGKILL）：清掉再抢一次
    rm -rf "$LOCK_DIR" 2>/dev/null || true
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        echo "无法获取刷新循环锁 $LOCK_DIR，本实例退出" >&2
        exit 0
    fi
fi
printf '%s\n' "$$" >"$LOCK_DIR/pid" 2>/dev/null || true

TICKS=0
LOOP=""
SERVE_PID=""
cleanup() {
    trap - INT TERM EXIT
    [ -n "$SERVE_PID" ] && kill "$SERVE_PID" 2>/dev/null
    [ -n "$LOOP" ] && kill "$LOOP" 2>/dev/null
    [ -n "$LOOP" ] && wait "$LOOP" 2>/dev/null
    rm -rf "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup INT TERM EXIT

(
    while :; do
        sleep "$(jitter_seconds "$INTERVAL")"
        TICKS=$((TICKS + 1))
        refresh || true
        if [ -n "$CI_REPOS" ] && [ $((TICKS % CI_EVERY)) -eq 0 ]; then
            refresh_ci || true
        fi
    done
) &
LOOP=$!

cd "$DASH" || exit 1
# serve.py 放后台再 wait（**不要**改成前台直跑）：POSIX sh 会等前台命令结束才执行
# trap，dashboard-service.sh 的 TERM 会被前台 python 阻塞 → 10s 后 SIGKILL →
# EXIT trap 不执行 → 刷新循环被孤儿化（实测漏了 4 个，从周日跑到今天）。
# 后台 + wait 时 TERM 能立刻进 trap，把 serve.py 与循环一起收干净。
python3 serve.py --status "$STATUS" --port "$PORT" --host "$HOST" &
SERVE_PID=$!
wait "$SERVE_PID"
rc=$?
SERVE_PID=""
exit "$rc"

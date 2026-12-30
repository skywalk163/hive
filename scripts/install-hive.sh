#!/bin/sh
# hive 一键干净安装（Linux / FreeBSD / macOS）—— T-1611
#
# 用法：
#   sh scripts/install-hive.sh [-d|--target DIR] [-r|--remote URL] [-b|--branch BRANCH]
#                              [--no-fresh] [--python PYTHON] [-h|--help]
#
# 流程：安全校验目标目录（非空拒绝，不删任何已有文件）→ git clone
#       → hive.py --dir <target> init --fresh --force（默认）→ 打印下一步。
# 环境变量：HIVE_GIT 覆盖 git 可执行文件（测试用假 git）；HIVE_PYTHON 覆盖 python。
# 不写任何 token / 密钥。

set -eu

DEFAULT_REMOTE="https://github.com/skywalk163/hive.git"
TARGET="hive"
REMOTE="$DEFAULT_REMOTE"
BRANCH="main"
FRESH=1
PYTHON_BIN="${HIVE_PYTHON:-}"
GIT_BIN="${HIVE_GIT:-git}"

usage() {
    cat <<'EOF'
hive 一键干净安装（sh）
  -d, --target DIR     目标目录（默认 ./hive）
  -r, --remote URL     git 远端（默认 https://github.com/skywalk163/hive.git）
  -b, --branch NAME    分支（默认 main；干净分支可用 seed）
      --no-fresh       clone 后不执行 init --fresh
      --python PATH    python 解释器（默认自动找 python3 / python）
  -h, --help           显示本帮助

说明：目标目录非空时直接拒绝（不会删除/覆盖任何已有文件）。
clone 后默认执行 `hive.py --dir <target> init --fresh --force` 得到干净工作区。
EOF
}

die() {
    echo "错误: $*" >&2
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        -d|--target|--dir)
            [ $# -ge 2 ] || die "参数 $1 需要一个目录"
            TARGET="$2"; shift 2 ;;
        -r|--remote)
            [ $# -ge 2 ] || die "参数 $1 需要一个 URL"
            REMOTE="$2"; shift 2 ;;
        -b|--branch)
            [ $# -ge 2 ] || die "参数 $1 需要一个分支名"
            BRANCH="$2"; shift 2 ;;
        --no-fresh)
            FRESH=0; shift ;;
        --fresh)
            FRESH=1; shift ;;
        --python)
            [ $# -ge 2 ] || die "参数 $1 需要一个解释器路径"
            PYTHON_BIN="$2"; shift 2 ;;
        -h|--help)
            usage; exit 0 ;;
        *)
            die "未知参数: $1（用 --help 查看用法）" ;;
    esac
done

# 1) 目标目录安全校验：非空拒绝（绝不删除/覆盖已有目录）
if [ -e "$TARGET" ]; then
    if [ ! -d "$TARGET" ]; then
        die "目标路径已存在且不是目录: $TARGET"
    fi
    if [ -n "$(ls -A "$TARGET" 2>/dev/null)" ]; then
        die "目标目录非空，拒绝覆盖: ${TARGET}（请换一个空目录或手动清理）"
    fi
fi

# 2) git clone
if ! command -v "$GIT_BIN" >/dev/null 2>&1 && [ ! -x "$GIT_BIN" ]; then
    die "找不到 git（可用 HIVE_GIT 指定）"
fi
echo "[install] git clone --branch $BRANCH $REMOTE -> $TARGET"
if ! "$GIT_BIN" clone --branch "$BRANCH" "$REMOTE" "$TARGET"; then
    die "git clone 失败（远端不可达 / 分支不存在？）；目标目录未重置，请检查后重试"
fi

# 3) 找 python
if [ -z "$PYTHON_BIN" ]; then
    if [ -x "$TARGET/python3" ]; then
        PYTHON_BIN="$TARGET/python3"
    elif command -v python3 >/dev/null 2>&1; then
        PYTHON_BIN="python3"
    elif command -v python >/dev/null 2>&1; then
        PYTHON_BIN="python"
    else
        die "找不到 python3/python（用 --python 或 HIVE_PYTHON 指定）"
    fi
fi

[ -f "$TARGET/hive.py" ] || die "clone 结果缺少 hive.py: $TARGET/hive.py（分支不对？）"

# 4) 干净初始化（默认 fresh；显式 --force 表示安装器确认清理维护者 live 数据）
if [ "$FRESH" -eq 1 ]; then
    echo "[install] 干净初始化: hive.py --dir $TARGET init --fresh --force"
    if ! "$PYTHON_BIN" "$TARGET/hive.py" --dir "$TARGET" init --fresh --force; then
        die "init --fresh 失败；可手动执行: $PYTHON_BIN $TARGET/hive.py --dir $TARGET init --fresh --force"
    fi
fi

# 5) 下一步
echo ""
echo "安装完成: $TARGET"
echo "下一步："
echo "  cd $TARGET"
echo "  $PYTHON_BIN hive.py --dir . workspace status   # 应为 kind=seed"
echo "  $PYTHON_BIN hive.py --dir . doctor"
echo "  $PYTHON_BIN hive.py --dir . status --json"
echo "详见 docs/新用户安装.md（升级：python3 scripts/upgrade_from_seed.py <seed> --target . --apply）"
echo "注意：不要把任何 token / 密钥写进仓库或本脚本。"

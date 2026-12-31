#!/bin/sh
# 光明四件套一键部署包 —— 冒烟脚本（骨架）
# 用法：sh smoke.sh   （在 deploy/oneclick 目录下执行）
# 逐服务打印 PASS/FAIL；有失败则非零退出。诚实边界：未经真机容器实测。
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
COMPOSE_FILE="docker-compose.yml"
PASS_COUNT=0
FAIL_COUNT=0

check_item() {
  NAME="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    echo "PASS  $NAME"
    PASS_COUNT=$((PASS_COUNT + 1))
  else
    echo "FAIL  $NAME  （命令：$*）"
    FAIL_COUNT=$((FAIL_COUNT + 1))
  fi
}

# light：CLI 存活检查
check_item "light CLI (light --version)" docker compose -f "$COMPOSE_FILE" exec -T light light --version
# hive：CLI 存活检查
check_item "hive CLI (hive.py -V)" docker compose -f "$COMPOSE_FILE" exec -T hive python /app/hive.py --dir /app -V
# beacon：HTTP 健康端点占位
check_item "beacon HTTP /health" docker compose -f "$COMPOSE_FILE" exec -T beacon curl -fsS http://127.0.0.1:8700/health
# lightmem：HTTP 健康端点占位
check_item "lightmem HTTP /health" docker compose -f "$COMPOSE_FILE" exec -T lightmem curl -fsS http://127.0.0.1:8792/health

echo "[oneclick] 冒烟结果：PASS=${PASS_COUNT} FAIL=${FAIL_COUNT}"
if [ "$FAIL_COUNT" -ne 0 ]; then
  echo "[oneclick][错误] 冒烟存在失败项；排查：docker compose -f $COMPOSE_FILE logs --tail=100 <服务名>" >&2
  exit 1
fi
echo "[oneclick] 冒烟全部通过。"

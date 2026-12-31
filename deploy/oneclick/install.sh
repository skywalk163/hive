#!/bin/sh
# 光明四件套一键部署包 —— 安装脚本（骨架）
# 用法：sh install.sh   （在 deploy/oneclick 目录下执行，可先生成 .env）
# 诚实边界：本脚本未经真机容器实测；任何一步失败都会非零退出。
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

COMPOSE_FILE="docker-compose.yml"
ENV_FILE=".env"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"
SERVICES="light hive beacon lightmem"

echo "[oneclick] 检查 docker / docker compose v2 ..."
if ! command -v docker >/dev/null 2>&1; then
  echo "[oneclick][错误] 未找到 docker，请先安装 Docker Engine。" >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "[oneclick][错误] 未找到 docker compose v2（请安装 docker-compose-plugin）。" >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "[oneclick][错误] 无法连接 Docker 守护进程（dockerd 是否已启动？当前用户是否有权限？）。" >&2
  exit 1
fi

if [ ! -f "$ENV_FILE" ]; then
  echo "[oneclick] 未找到 .env，从 .env.example 复制 ..."
  cp "$ENV_FILE.example" "$ENV_FILE" 2>/dev/null || cp ".env.example" "$ENV_FILE"
  echo "[oneclick] 已生成 .env：请先按需修改四仓路径、端口与 ADMIN_PASSWORD，再重新执行 sh install.sh。" >&2
  exit 1
fi

echo "[oneclick] 启动四件套：docker compose -f $COMPOSE_FILE up -d --build ..."
if ! docker compose -f "$COMPOSE_FILE" up -d --build; then
  echo "[oneclick][错误] docker compose up 失败。排查：docker compose -f $COMPOSE_FILE logs" >&2
  exit 1
fi

echo "[oneclick] 等待服务健康（超时 ${HEALTH_TIMEOUT}s）..."
ELAPSED=0
while [ "$ELAPSED" -lt "$HEALTH_TIMEOUT" ]; do
  ALL_OK=1
  for svc in $SERVICES; do
    CID="$(docker compose -f "$COMPOSE_FILE" ps -q "$svc" 2>/dev/null || true)"
    if [ -z "$CID" ]; then
      ALL_OK=0
      continue
    fi
    STATUS="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CID" 2>/dev/null || echo unknown)"
    if [ "$STATUS" != "healthy" ]; then
      ALL_OK=0
    fi
  done
  if [ "$ALL_OK" -eq 1 ]; then
    echo "[oneclick] 四个服务均已 healthy。"
    break
  fi
  sleep 5
  ELAPSED=$((ELAPSED + 5))
done

if [ "$ALL_OK" -ne 1 ]; then
  echo "[oneclick][错误] 等待健康超时（${HEALTH_TIMEOUT}s）。排查建议：" >&2
  echo "  - docker compose -f $COMPOSE_FILE ps" >&2
  echo "  - docker compose -f $COMPOSE_FILE logs --tail=100 <服务名>" >&2
  echo "  - 检查 .env 中四仓路径是否指向含 Dockerfile 的仓库根" >&2
  exit 1
fi

echo "[oneclick] 部署完成。访问入口（端口取自 .env，默认）："
echo "  light    : http://127.0.0.1:${LIGHT_PORT:-18080}"
echo "  hive     : http://127.0.0.1:${HIVE_PORT:-18788}"
echo "  beacon   : http://127.0.0.1:${BEACON_PORT:-18790}"
echo "  lightmem : http://127.0.0.1:${LIGHTMEM_PORT:-18792}"
echo "[oneclick] 冒烟检查：sh smoke.sh"

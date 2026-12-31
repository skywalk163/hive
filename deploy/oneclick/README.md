# 光明四件套一键部署包（deploy/oneclick）

目标：空机器 30 分钟跑通 **light + hive + beacon + lightmem**（对应 2027 年度开发计划 Q1 1.10）。
本目录是**部署包骨架**（compose + 脚本 + 文档 + 静态测试），**未经真机容器实测**；真机 30 分钟实测为待执行项。

## 前置条件

- Docker Engine 24+ 与 Docker Compose v2（`docker compose version` 可用）；当前用户有 docker 权限（或 sudo）。
- git（把四个仓库拉到本机；各仓需提供可构建的 `Dockerfile` 或在 `.env` 中指定 `*_DOCKERFILE`）。
- 建议资源：4 核 CPU / 8GB 内存 / 20GB 可用磁盘（四服务同机部署；仅为建议值，未实测）。
- 端口：默认高位端口 `18080`（light）、`18788`（hive）、`18790`（beacon）、`18792`（lightmem），避开常用占用端口；可在 `.env` 改。
- 网络：首次 `--build` 需要能拉取基础镜像；离线环境需自备镜像/离线包（见「待办」）。

## 30 分钟流程

```sh
# 1. 复制环境变量并填写（四仓绝对路径、端口、数据目录、管理员口令）
cp .env.example .env
vi .env           # 至少改 LIGHT_DIR/HIVE_DIR/BEACON_DIR/LIGHTMEM_DIR 与 ADMIN_PASSWORD

# 2. 安装（检查 docker/compsoe → up -d --build → 轮询 healthcheck 超时 300s）
sh install.sh

# 3. 冒烟（逐服务 PASS/FAIL，有失败非零退出）
sh smoke.sh
```

- `HEALTH_TIMEOUT=600 sh install.sh` 可调整等待健康超时（默认 300 秒）。
- 安装脚本在缺 `.env` 时会从 `.env.example` 复制并退出，提示先修改后再运行（不会拿默认口令启动）。

## 四个服务是什么

| 服务 | 仓库（`.env` 变量） | 默认端口 | 作用 | 健康检查（占位/骨架） |
|------|---------------------|---------:|------|------------------------|
| `light` | 光明编译器/工具链（`LIGHT_DIR`） | 18080→8000 | 光明语言编译器与运行时（CLI / 工具服务） | `light --version`（或 `python -m cli.light --version`） |
| `hive` | 协同任务总线（`HIVE_DIR`，本仓） | 18788→8788 | hive 协调仓 / 看板 / 任务总线 | `python /app/hive.py --dir /app -V` |
| `beacon` | 灯台（`BEACON_DIR`） | 18790→8700 | 影子评估/信号与预算治理服务 | HTTP `GET /health` 占位（待实现对齐） |
| `lightmem` | 光明记忆（`LIGHTMEM_DIR`） | 18792→8792 | 记忆服务（MCP/SDK/OpenAPI） | HTTP `GET /health` 占位（待实现对齐） |

数据统一挂到宿主机 `${DATA_ROOT:-./data}/<服务名>`；`hive` 额外只读挂载源码目录 `/app` 供 CLI 健康检查。

## 卸载 / 清理

```sh
docker compose -f docker-compose.yml down -v     # 停止并删除容器/网络/匿名卷
# 数据目录（默认 ./data）如需清空请手动确认后删除：
# rm -rf ./data
```

## 诚实边界（必读）

- **本骨架未经真机容器实测**；四个服务的 `Dockerfile`、`command` 与 HTTP `/health` 端点均为骨架占位，
  真机上首次运行大概率需要按各仓实际入口调整。**真机 30 分钟实测为待执行项**。
- 本骨架不含任何真实密钥；`ADMIN_PASSWORD` 只是占位符 `请改我`，compose 用 `${ADMIN_PASSWORD:?…}` 强制从 `.env` 读入。
- 不承诺镜像体积、启动耗时与跨平台（Windows/macOS Docker Desktop 未验证）；脚本为 POSIX `sh`，LF 行尾。
- 详细口径、架构与待办见仓库根 `docs/一键部署包.md`。

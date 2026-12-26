# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像、compose 编排、entrypoint 与升级流程。

## 部署形态

用 Docker Compose 启动 `db`、`host`、`web` 三个服务。可以[从源码构建镜像](#镜像)、[用已有镜像启动完整栈](#使用已有镜像启动完整栈)，也可以单独[预览控制台](#预览控制台)。

```
            ┌───────────────────────────┐
边缘代理 ──▶│ web   Caddy 静态 + 反代     │
            │       /api /mcp /auth      │
            └────────────┬──────────────┘
                         ▼
            ┌───────────────────────────┐
            │ host  pm-host 控制面       │
            │       迁移 + 凭据引导       │
            └────────────┬──────────────┘
                         ▼
            ┌───────────────────────────┐
            │ db    PostgreSQL 16        │
            └───────────────────────────┘
```

- 默认启动 `db`、`host`、`web`。使用现有 PostgreSQL 时请按[外接数据库](#外接数据库)的步骤只启动后两个服务。
- **控制台与 Host 同源**：`web` 同时托管静态资源并反代 API，TLS 由前置边缘代理终止。
- **独立验证节点**由用户在自己的设备上安装。默认栈不包含 verifier 或独立验证服务，参见[客户端接入步骤](#独立验证节点)。

## 镜像

在本仓旁准备 [Engine](https://github.com/ProofMesh-org/ProofMesh/tree/42f7ba38ac8bab770290655664d4553bd2bb08de) 和 [Web](https://github.com/ProofMesh-org/proofmesh-web/tree/0b148b2ee09fb49943c45d24f083edba29065155) 两个源码目录。下方示例与 `release-pins.json` 及 CI 使用相同的固定提交。已有检出目录时，确认版本即可。所有构建命令在 daemon 仓库根目录执行。

```sh
git clone --filter=blob:none --branch main --single-branch https://github.com/ProofMesh-org/ProofMesh.git ../ProofMesh
git -C ../ProofMesh switch --detach 42f7ba38ac8bab770290655664d4553bd2bb08de
git clone --filter=blob:none --branch main --single-branch https://github.com/ProofMesh-org/proofmesh-web.git ../proofmesh-web
git -C ../proofmesh-web switch --detach 0b148b2ee09fb49943c45d24f083edba29065155

docker buildx build --load -f host/Dockerfile --build-context daemon=. \
  --build-arg ENGINE_COMMIT="$(git -C ../ProofMesh rev-parse HEAD)" \
  -t proofmesh-daemon:host-local ../ProofMesh
docker buildx build --load -f web/Dockerfile \
  --build-arg WEB_COMMIT="$(git -C ../proofmesh-web rev-parse HEAD)" \
  -t proofmesh-daemon:web-local ../proofmesh-web
```

Host 的主构建上下文为 Engine，命名上下文 `daemon` 提供入口和探针。Rust 编译时嵌入 PostgreSQL 迁移清单。运行镜像保留 Python 标准库用于启动、引导和健康检查。验证节点由参与者单独安装。

Daemon CI 在原生 AMD64 和 ARM64 运行器上构建两个镜像并执行[完整栈测试](#完整栈测试)，不推送镜像。Console image 工作流单独发布控制台镜像。

## 凭据边界

- **Host 管理令牌**保存在 `/state/host.token`（`0600`），状态目录权限为 `0700`。Compose 仅将 `state` 卷挂给 Host。宿主机管理员和拥有 Docker 管理权限的人员仍可读取卷或容器日志。
- **成员令牌**由站点的账号和设备授权流程管理。引导脚本不生成成员名册或验证节点凭据。
- **独立验证节点凭据**由 Client 安装器（`proofmesh-client`）管理，与 Host 管理令牌分开保存。不要将 Host 管理令牌或 GitHub PAT 填入验证节点配置，也不要将验证节点凭据写入本仓的 `.env`。

## 首次启动

入口脚本通过环境变量传入数据库连接串，执行 `pm-host --migrate`，成功后运行 `bootstrap.py`，最后以 `exec pm-host` 启动服务。只有连接失败（退出码 3）会重试。`PROOFMESH_DB_WAIT_SECONDS` 默认 60 秒，设为 0 只尝试一次。该时间限制重试窗口，已开始的迁移会继续执行。检测到迁移记录不一致（退出码 2）或其他错误时，本次启动在引导前停止。升级已有数据库前请先备份。

> 首次生成的 Host 管理令牌会随控制台地址提示以明文写入 stderr 一次，容器日志可能长期保留该值。请立即安全保存令牌，限制日志访问和保留时间，勿粘贴到聊天或工单。疑似泄露时立即撤销并轮换。保留原 `state` 卷和有效令牌文件时，重启不会再次打印令牌。

请使用 Host 运行用户拥有的私有 Linux 状态卷，确保其父目录可信，文件系统支持目录加锁和同步。有效的 `host.token` 必须由该用户拥有、只含一行非空可打印文本（首尾不能有空白），且是没有其他硬链接的普通文件。启动时会收紧权限，遇到无效文件或符号链接会停止。请核实卷和属主，必要时从可信备份恢复原文件。若写入完成后首启提示丢失，请由管理员从受保护的状态卷取回，勿删除文件重新生成。

控制台地址优先取 `PROOFMESH_PUBLIC_URL`，其次取 `PROOFMESH_ORIGIN`，最后根据 `PROOFMESH_BIND` 和 `PROOFMESH_PORT` 推导。对于端口范围或动态端口，请在宿主机运行 `docker compose port web 8080` 查看实际映射。

## 快速开始

### 预览控制台

将控制台仓库检出到本仓旁的 `../proofmesh-web`，然后在本仓根目录构建并启动镜像。[控制台源码](https://github.com/ProofMesh-org/proofmesh-web)

```sh
docker buildx build --load --file web/Dockerfile --tag proofmesh-daemon:web-local ../proofmesh-web
docker run --rm -p 127.0.0.1:8080:8080 proofmesh-daemon:web-local
```

在浏览器打开 `http://127.0.0.1:8080/` 即可查看控制台。要接通 API，在 `docker run` 中加上 `-e PROOFMESH_UPSTREAM=host:8788`，并将 `host:8788` 换成容器能访问的 Host 地址与端口。具备 GHCR 包读取权限的部署者也可以使用 Console image 工作流发布的 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`。

### 使用已有镜像启动完整栈

以下步骤使用栈内的 PostgreSQL 16。首次配置时运行 `cp .env.example .env`，然后在本机填写镜像与数据库配置。

- `POSTGRES_PASSWORD` 设置本地数据库的口令。默认连接串直接引用此值，可用 `openssl rand -hex 32` 生成。
- `PROOFMESH_HOST_IMAGE` 指向 Host 镜像，本地示例使用 `proofmesh-daemon:host-local`。
- `PROOFMESH_WEB_IMAGE` 默认取 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`；本地示例改为 `proofmesh-daemon:web-local`。
- `PROOFMESH_BIND` / `PROOFMESH_PORT` 决定 `web` 发布到宿主机的地址与端口（默认 `127.0.0.1:8080`），也决定首启提示里的控制台地址。
- 有前置 HTTPS 反代时，用 `PROOFMESH_ORIGIN` 设置公开站点的 origin，例如 `https://proofmesh.example`；若希望首启提示显示与邀请链接不同的地址，再设 `PROOFMESH_PUBLIC_URL`。
- verifier 不在这份配置里：需要验证算力的节点按[独立验证节点](#独立验证节点)在各自机器上部署。

镜像就绪后，先校验 Compose 配置，再启动。

```sh
docker compose config -q
docker compose up -d --wait
```

管理页面默认位于 `http://127.0.0.1:8080/admin`。通过 HTTPS 反代访问时使用公开站点的 `/admin`。

**管理已有成员令牌**需要显式启用 `admin-control`，默认关闭。Engine 4 的 `/api/admin/tokens` 支持查询，相关子路由可撤销令牌或调整信任状态。启用该路由组不会提供成员令牌签发功能。请先限制管理接口的访问范围，再按以下步骤启用。

1. 在 `.env` 中设置 `PROOFMESH_CAPABILITIES=core,admin-control`（默认值为 `core`）。首次设置可参考 `.env.example`。
2. 若原值为 `none`，请用所需的完整能力列表替换它。`none` 只能单独使用。保留健康检查所需的 `health`（包含在 `core` 中）。
3. 使用下方对应数据库的更新命令重建 Host 容器。详见 [Engine 路由配置](https://github.com/ProofMesh-org/ProofMesh/blob/main/docs/HOST_CONFIG_REFERENCE.md)。

### 外接数据库

在 `.env` 设置 `PROOFMESH_DATABASE_URL`，指向已就绪的外部 PostgreSQL。Compose 会先校验整份文件，仍需为本地 `POSTGRES_PASSWORD` 填写独立口令，勿复用外部数据库密码。

```sh
docker compose config -q
docker compose up -d --no-deps host web
```

`host` 默认依赖 `db`。省略 `--no-deps` 会同时启动本地数据库。上述命令不会停止已运行的本地数据库，也不会把本地数据复制到外部数据库。Host 启动时仍会对连接串指向的数据库执行 schema 迁移。

## 独立验证节点（verifier）

1. 确认目标 HTTPS 站点已启用独立验证服务（`/v1/enroll`，兼容回退 `/v1/draft/enroll`）；站点是否具备各身份的签发条件，以[官方客户端说明](https://github.com/ProofMesh-org/proofmesh-client#独立验证节点)的「独立验证节点」一节为准。仅启动本仓的三服务栈无法提供完整接入条件。
2. 在自己的设备上按同一说明运行安装器，选择菜单 **4**，按提示完成 GitHub 授权。安装器管理验证节点凭据与本机 Compose 配置。
3. 等待安装器完成 Lean 自检。默认以 `draft_verifier` 身份只接草稿；启用统一接入的站点，管理员可对现有令牌授予可信权限，容器通过自检与负向探针后承接正式 L1，取消授权自动退回草稿、无需重装或更换令牌。专注重档位的 Worker 按 [ProofMesh-Verifier](https://github.com/ProofMesh-org/ProofMesh-Verifier) 的说明独立配置。

已安装 `proofmesh-client` 时，也可运行 `python -m proofmesh_client login --url "$PROOFMESH_URL" --install verifier`，其中 `PROOFMESH_URL` 为目标 HTTPS 站点。安装器不通过明文环境变量传凭据，而是以 `PM_VERIFY_WORKER_TOKEN_FILE=/run/secrets/draft_pat` 挂载：优先以只读文件 secret 直接绑定（Mode A），不可读时改用外部命名卷 `<project>_pm_draft_pat`（Mode B，卷内权限 `0400`）。拥有 Docker 管理权限的人仍可读取卷或容器配置，请限制对 Docker 和渲染后配置的访问。

环境要求见客户端[兼容矩阵](https://github.com/ProofMesh-org/proofmesh-client/blob/main/docs/COMPATIBILITY.md)。维护者可参考 Engine 的 [deploy/verifier 模板](https://github.com/ProofMesh-org/ProofMesh/tree/main/deploy/verifier)。不同版本的 `PM_VERIFY_LEAN_MEMORY_MB` 默认值可能不同，请以所用安装器内置的模板为准。

### 从旧版独立 verifier 升级

在更新或移除旧检出目录前，先进入该目录，沿用原 Compose 项目名、环境文件和 `PROOFMESH_VERIFIER_IMAGE` 设置，仅停止旧的独立服务。

```sh
docker compose -f compose.verifier.yml stop verifier
```

将旧 `verifier.token` 移到 Git 工作树之外并限制读取权限。已跟踪的文件还需从 Git 索引移除。若令牌曾提交或疑似泄露，立即撤销并轮换，再清理历史副本。确认旧节点已停止后，按上方客户端步骤接入，勿复用旧令牌。

## 更新服务端镜像

本地构建的镜像需先按上面的命令重新构建，然后执行对应的 `up` 命令，跳过 `pull`。以下示例用于从镜像仓库更新。

使用栈内数据库时更新全部服务。

```sh
docker compose pull && docker compose up -d
```

外接数据库时只更新 Host 和控制台，继续跳过本地依赖。

```sh
docker compose pull host web
docker compose up -d --no-deps host web
```

## 成员客户端制品

默认的 Web 镜像只提供控制台，不包含成员客户端安装包，因而 `PROOFMESH_RUST_CLIENT_ARTIFACTS` 默认为 `false`。要在同一站点分发客户端，请先在边缘代理配置安装包、清单与校验文件的静态路由，核实返回的是对应制品，再设为 `true`。

## 健康检查

Host 的探针在容器内从 `/state/host.token` 读取管理令牌，按 `PROOFMESH_RUST_BIND` 动态解析本机目标地址与端口（默认 `127.0.0.1:8788`，`0.0.0.0` 映射至 `127.0.0.1`，`::` 映射至 `::1`）并请求 `/api/health`。仅 HTTP 200 视为健康。探针不跟随重定向，令牌不会出现在命令行。Compose 需要镜像内的 `python` 和 `/opt/proofmesh/host/healthcheck.py`，使用旧版或自备镜像前请核实。Web 的 `/healthz` 由 Caddy 直接响应，单独检查该路径无法确认上游 API 是否可用。

## 目录结构

```
compose.yml            服务端栈：db + host + web（不含独立验证服务）
release-pins.json      上游 Engine / Web / Verifier / Client 固定 40 位提交清单
web/Dockerfile         daemon-web：构建控制台并用 Caddy 托管
host/Dockerfile        编译原生 pm-host，打包非 root 运行环境
host/entrypoint.sh     执行原生迁移、引导凭据并启动 pm-host
host/healthcheck.py    在容器内检查需要认证的 Host 健康接口
host/bootstrap.py      首启生成 Host 管理令牌，并把令牌与控制台地址打印一次
tests/                 迁移、凭据权限、健康检查及完整栈测试
.github/workflows/     运行测试，构建两种镜像并单独发布控制台镜像
```

## 完整栈测试

在 Linux 上准备好本地 Docker 引擎、两个本地镜像、Docker Compose v2 和 Python 3.11 或更高版本后，从本仓根目录运行。

```sh
python3 -m unittest discover -s tests
PROOFMESH_HOST_IMAGE=proofmesh-daemon:host-local \
PROOFMESH_WEB_IMAGE=proofmesh-daemon:web-local \
python3 tests/smoke_stack.py
```

脚本为测试生成随机项目名和数据库口令，只在本机回环地址发布临时端口。它忽略部署用的 `.env` 及外接数据库连接串，按需拉取 `postgres:16`。先从空卷启动，再保留卷重建三个容器。两轮都会检查 Host 的 UID 与文件权限、`pm-host --check-migrations`、控制台 `/join` 和 `/healthz`、经 Web 代理的 `/api/health` 未认证 401 和认证 200。重建后验证数据库标记和管理令牌不变，首启提示不重复。

脚本结束时删除该测试项目和其卷。请勿对保存真实数据的部署运行 `docker compose down -v`。

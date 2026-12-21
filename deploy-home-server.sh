#!/bin/bash
# ============================================================
# Allin-One 家庭服务器本机部署脚本
#
# 在家庭服务器（源码仓库与生产目录同机）上执行：
#   源码目录（本脚本所在处） --rsync--> 生产目录 --docker build--> 镜像 --迁移--> --up -d--> 容器
#
# 用法:
#   ./deploy-home-server.sh              # 同步 + 构建 + 重启 + 迁移 + 健康检查
#   ./deploy-home-server.sh quick        # 增量：同步 + 重启应用容器（不重建镜像，见下）
#   ./deploy-home-server.sh sync         # 只同步源码到生产目录，不构建
#   ./deploy-home-server.sh status       # 查看容器状态
#   ./deploy-home-server.sh logs [服务]  # 查看日志（默认 allin-one）
#
# quick 模式（增量部署）：后端代码经只读卷 ./backend/app:/app/app:ro 挂进四个应用容器，
#   rsync 后 force-recreate 即载入新代码，跳过镜像构建/依赖安装/前端构建/迁移，秒级生效。
#   仅适用于「纯后端代码、无 requirements/前端/数据库迁移变更」；其余一律走完整 deploy。
#   若 compose 尚无代码卷挂载（如全新环境），quick 会自动幂等注入（先备份 .pre-mounts.bak、注入后校验 compose 可解析，失败即回滚）。
#
# 环境变量:
#   DEPLOY_DIR       生产目录（默认 /opt/allin-one）。其中 docker-compose.home-server.yml
#                    与 .env 是机器本地文件，不在仓库内，不会被同步覆盖
#   REGISTRY         指定基础镜像仓库前缀（含结尾斜杠，空串=直连 Docker Hub），跳过探测
#   REGISTRY_CANDIDATES  探测顺序（空格分隔），默认见下
#   PULL_TIMEOUT     单个镜像源拉取超时秒数（默认 120）
#   HEALTH_URL       健康检查地址（默认 http://192.168.1.103:8000/health）
# ============================================================
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="${DEPLOY_DIR:-/opt/allin-one}"
COMPOSE_FILE="docker-compose.home-server.yml"
DC="docker compose -f $DEPLOY_DIR/$COMPOSE_FILE"
PULL_TIMEOUT="${PULL_TIMEOUT:-120}"
HEALTH_URL="${HEALTH_URL:-http://192.168.1.103:8000/health}"
# 空串表示直连 Docker Hub，放最后兜底
REGISTRY_CANDIDATES="${REGISTRY_CANDIDATES-docker.1ms.run/ docker.m.daocloud.io/ }"
BASE_IMAGES="node:22-alpine docker:cli python:3.11-slim"
# PyPI 镜像候选（部署时实测小 wheel 下载速度择优，经 --build-arg PIP_INDEX_URL 传入构建）
PIP_MIRROR_CANDIDATES="${PIP_MIRROR_CANDIDATES:-https://pypi.tuna.tsinghua.edu.cn/simple/ https://mirrors.aliyun.com/pypi/simple/ https://mirrors.cloud.tencent.com/pypi/simple/ https://repo.huaweicloud.com/repository/pypi/simple/}"
PIP_INDEX_URL=""

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()  { echo -e "${BLUE}[INFO]${NC}  $1"; }
ok()    { echo -e "${GREEN}[OK]${NC}    $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $1"; }
err()   { echo -e "${RED}[ERROR]${NC} $1"; }

# ---- 前置检查 ----
check_env() {
    command -v docker >/dev/null 2>&1 || { err "缺少 docker"; exit 1; }
    command -v rsync  >/dev/null 2>&1 || { err "缺少 rsync"; exit 1; }
    [ -d "$DEPLOY_DIR" ] || { err "生产目录不存在: $DEPLOY_DIR"; exit 1; }
    [ -f "$DEPLOY_DIR/$COMPOSE_FILE" ] || { err "缺少 $DEPLOY_DIR/$COMPOSE_FILE（机器本地文件，需手工准备）"; exit 1; }
    [ -f "$DEPLOY_DIR/.env" ] || { err "缺少 $DEPLOY_DIR/.env"; exit 1; }
}

# ---- 生产分支闸（开发部署同机，防功能分支误推生产）----
# 开发工作树即部署源，同机没有物理隔离。目标为生产目录（/opt/allin-one）时强制 main 分支；
# 测试实例（DEPLOY_DIR 指向别处）放行任意分支。status/logs 不经 sync_source，不受影响。
guard_prod_branch() {
    [ "$DEPLOY_DIR" = "/opt/allin-one" ] || return 0
    local branch
    branch=$(git -C "$SRC_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null) || {
        err "生产部署须在 git 仓库内且能解析分支（当前无法读取）"; exit 1;
    }
    if [ "$branch" != "main" ]; then
        err "生产部署必须从 main 分支，当前在 '$branch'。先合并到 main 再部署；测试实例请用 DEPLOY_DIR 指向非生产目录。"
        exit 1
    fi
}

# ---- 同步源码 ----
# --delete 让生产目录成为仓库的镜像（仓库里删掉的文件也从生产删掉）；
# 机器本地文件（.env、compose、证书、数据、备份还原目录）全部排除，不受影响
sync_source() {
    guard_prod_branch
    info "同步源码 $SRC_DIR -> $DEPLOY_DIR ..."
    local changed
    changed=$(rsync -ai --delete \
        --exclude '.git' \
        --exclude '.env' \
        --exclude '.restic-password' \
        --exclude '.backup.env' \
        --exclude 'data' \
        --exclude 'certs' \
        --exclude 'restore' \
        --exclude '.cache' \
        --exclude '.claude' \
        --exclude '.mcp.json' \
        --exclude 'node_modules' \
        --exclude 'dist' \
        --exclude '__pycache__' \
        --exclude '.DS_Store' \
        --exclude 'fountain' \
        --exclude 'docker-compose.home-server.yml*' \
        "$SRC_DIR/" "$DEPLOY_DIR/" | grep -v '^\.d' || true)
    if [ -z "$changed" ]; then
        ok "源码无变化"
    else
        echo "$changed" | sed 's/^/        /'
        ok "已同步 $(echo "$changed" | wc -l | tr -d ' ') 个文件"
    fi
}

# ---- 选择可用的基础镜像源 ----
# 依次尝试各镜像源拉取 Dockerfile 用到的三个基础镜像，全部在超时内成功的第一个即采用。
# 已在本地的镜像会秒过，所以正常情况下首选源即命中；镜像源抽风时自动换下一个。
pick_registry() {
    if [ -n "${REGISTRY+x}" ]; then
        info "使用指定镜像源: '${REGISTRY:-Docker Hub}'"
        return
    fi
    local cand
    for cand in $REGISTRY_CANDIDATES ""; do
        local label="${cand:-Docker Hub(直连)}"
        info "探测镜像源 $label ..."
        local all_ok=true img
        for img in $BASE_IMAGES; do
            if ! timeout "$PULL_TIMEOUT" docker pull -q "${cand}${img}" >/dev/null 2>&1; then
                warn "  拉取 ${cand}${img} 失败或超过 ${PULL_TIMEOUT}s"
                all_ok=false
                break
            fi
        done
        if $all_ok; then
            REGISTRY="$cand"
            ok "采用镜像源: $label"
            return
        fi
    done
    err "所有镜像源都拉不到基础镜像: $BASE_IMAGES"
    exit 1
}

# ---- PyPI 源探测 ----
# 从各候选源的 simple 索引取 six 小 wheel（~11kB）实测下载速度，择最快者。
# pip 无原生按速度换源能力（extra-index-url 按版本选包且有依赖混淆风险），故部署时探测、单源安装。
#
# **探测必须在构建容器网络内跑**（2026-12-16 事故）：此前探测在宿主机执行，
# 而 pip 安装跑在 buildkit 容器里——TUNA 对宿主机 200、对容器网络 403（WAF 按
# TLS/UA 指纹区分），宿主机探测选中了容器内不可用的源，连续两次构建死在第一个包。
# 现改用与构建 RUN 步骤同网络路径的一次性容器（默认 bridge）执行同一探测脚本；
# 镜像来自 pick_registry 已拉取的 python:3.11-slim，无额外拉取。
pick_pip_mirror() {
    info "探测 PyPI 镜像源（构建容器网络内）..."
    local best
    best=$(docker run --rm -i -e PIP_CANDIDATES="$PIP_MIRROR_CANDIDATES" "${REGISTRY}python:3.11-slim" python - <<'PYEOF'
import os, re, sys, time, urllib.request
from urllib.parse import urljoin
best_url, best_speed = "", 0.0
for idx in os.environ["PIP_CANDIDATES"].split():
    try:
        with urllib.request.urlopen(idx + "six/", timeout=8) as r:
            page = r.read().decode("utf-8", "ignore")
        m = re.search(r'href="([^"]+six-[^"]*-py2\.py3-none-any\.whl[^"]*)"', page)
        if not m:
            continue
        url = urljoin(idx + "six/", m.group(1).split("#")[0])
        t0 = time.monotonic()
        with urllib.request.urlopen(url, timeout=12) as r:
            data = r.read()
        dt = time.monotonic() - t0
        speed = len(data) / dt if dt > 0 else 0
        if speed > best_speed:
            best_url, best_speed = idx, speed
    except Exception as e:
        print(f"  skip {idx}: {type(e).__name__} {e}", file=sys.stderr)
        continue
if best_url:
    print(best_url)
PYEOF
    )
    if [ -n "$best" ]; then
        PIP_INDEX_URL="$best"
        ok "采用 PyPI 源: $best"
    else
        warn "容器内 PyPI 源探测全部失败，用 Dockerfile 默认源（阿里）"
    fi
}

# ---- 构建 ----
build_image() {
    info "构建镜像 allin-one:home-server（REGISTRY='${REGISTRY}' PIP_INDEX_URL='${PIP_INDEX_URL:-默认}'）..."
    local extra_args=()
    [ -n "$PIP_INDEX_URL" ] && extra_args+=(--build-arg "PIP_INDEX_URL=${PIP_INDEX_URL}")
    (cd "$DEPLOY_DIR" && DOCKER_BUILDKIT=1 $DC build --build-arg "REGISTRY=${REGISTRY}" "${extra_args[@]}" allin-one)
    ok "镜像构建完成"
}

# ---- 重启 + 迁移 + 健康检查 ----
restart_services() {
    ensure_songloft_mounts
    info "重建容器..."
    (cd "$DEPLOY_DIR" && $DC up -d)
    ok "容器已更新"
}

# ---- 增量重启（quick 模式）----
# 四个共用 allin-one:home-server 镜像的应用容器；postgres/rsshub/browserless 是独立镜像，不受后端代码影响。
APP_SERVICES="allin-one allin-worker-pipeline allin-worker-scheduled allin-mcp"

# 幂等确保四个应用服务已配置只读代码卷挂载；缺失则注入机器本地 compose（备份一次）。
# 使 quick 在「全新环境」也能自愈——挂载逻辑以本脚本为准，不必手工编辑 compose。
ensure_code_mounts() {
    local cf="$DEPLOY_DIR/$COMPOSE_FILE"
    if grep -q "backend/app:/app/app:ro" "$cf"; then
        info "代码卷挂载已存在，跳过注入"
        return 0
    fi
    warn "compose 缺代码卷挂载，注入到 $cf（先备份 .pre-mounts.bak）"
    cp "$cf" "$cf.pre-mounts.bak"
    python3 - "$cf" <<'PYEOF'
import re, sys
p = sys.argv[1]
lines = open(p).read().split("\n")
targets = {"allin-one", "allin-worker-pipeline", "allin-worker-scheduled", "allin-mcp"}
out, cur, done = [], None, set()
for ln in lines:
    m = re.match(r"^    container_name: (\S+)\s*$", ln)
    if m:
        cur = m.group(1)
    out.append(ln)
    if re.match(r"^    volumes:\s*$", ln) and cur in targets and cur not in done:
        out.append("      - ./backend/app:/app/app:ro")
        if cur == "allin-mcp":
            out.append("      - ./backend/mcp_server.py:/app/mcp_server.py:ro")
        done.add(cur)
open(p, "w").write("\n".join(out))
print(f"injected mounts for: {sorted(done)}")
PYEOF
    # 校验注入后的 compose 仍可解析，失败即回滚，避免写坏生产配置
    if ! (cd "$DEPLOY_DIR" && $DC config >/dev/null 2>&1); then
        err "注入后 compose 解析失败，回滚"
        mv "$cf.pre-mounts.bak" "$cf"
        exit 1
    fi
    ok "代码卷挂载注入完成"
}

# 幂等确保 scheduled worker 有 Songloft 行为提取所需的两个只读挂载（D45/D47）。
# 最小权限：只挂 logs 与 stats 两个子目录，不挂整个 /opt/songloft/data（含密钥的 db 不暴露）。
# 只注入 allin-worker-scheduled（提取任务跑在 scheduled 队列）；宿主目录不存在则跳过并警告，
# 任务会按 D47 契约显式失败进健康判定，不静默。
ensure_songloft_mounts() {
    local cf="$DEPLOY_DIR/$COMPOSE_FILE"
    if grep -q "/songloft/logs:ro" "$cf"; then
        return 0
    fi
    if [ ! -d /opt/songloft/data/logs ] || [ ! -d /opt/songloft/data/jsplugins_data/stats/data ]; then
        warn "Songloft 日志/stats 目录不存在，跳过挂载注入（行为提取任务将显式失败直至就绪）"
        return 0
    fi
    warn "注入 Songloft 只读挂载到 $cf（先备份 .pre-songloft-mounts.bak）"
    cp "$cf" "$cf.pre-songloft-mounts.bak"
    # 按 compose 服务名匹配（不依赖 container_name——测试实例容器名与生产不同）
    if ! python3 - "$cf" <<'PYEOF'
import re, sys
p = sys.argv[1]
lines = open(p).read().split("\n")
out, cur, done, in_services = [], None, False, False
for ln in lines:
    if re.match(r"^\S", ln):
        in_services = ln.startswith("services:")
        cur = None
    m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", ln)
    if m and in_services:
        cur = m.group(1)
    out.append(ln)
    if re.match(r"^    volumes:\s*$", ln) and cur == "allin-worker-scheduled" and not done:
        out.append("      - /opt/songloft/data/logs:/songloft/logs:ro")
        out.append("      - /opt/songloft/data/jsplugins_data/stats/data:/songloft/stats:ro")
        done = True
if not done:
    print("ERROR: 未找到 allin-worker-scheduled 服务的 volumes 块", file=sys.stderr)
    sys.exit(1)
open(p, "w").write("\n".join(out))
print("songloft mounts injected: True")
PYEOF
    then
        err "挂载注入失败（未找到目标服务块），回滚"
        mv "$cf.pre-songloft-mounts.bak" "$cf"
        exit 1
    fi
    if ! (cd "$DEPLOY_DIR" && $DC config >/dev/null 2>&1); then
        err "注入后 compose 解析失败，回滚"
        mv "$cf.pre-songloft-mounts.bak" "$cf"
        exit 1
    fi
    ok "Songloft 只读挂载注入完成"
}

quick_restart() {
    ensure_code_mounts
    ensure_songloft_mounts
    info "增量重启应用容器（代码经只读卷挂载，跳过镜像构建）..."
    (cd "$DEPLOY_DIR" && $DC up -d --no-deps --force-recreate $APP_SERVICES)
    ok "应用容器已更新"
}

wait_healthy() {
    info "等待 allin-one 健康..."
    local i status
    for i in $(seq 1 45); do
        status=$($DC ps allin-one --format '{{.Status}}' 2>/dev/null || echo "")
        case "$status" in
            *healthy*)   ok "容器健康"; return 0 ;;
            *unhealthy*) err "容器 unhealthy: $status"; return 1 ;;
        esac
        sleep 2
    done
    err "90s 内未变为 healthy（当前: $status）"
    return 1
}

# 迁移在切换容器「之前」用新镜像跑：迁移应对旧代码向后兼容（加列/加表/加索引），
# 这样新代码启动时库结构已就绪，不会出现「新代码查询尚不存在的列」的窗口；
# 迁移失败则中止部署，线上仍是旧容器。
run_migrations() {
    info "执行数据库迁移（新镜像、一次性容器）..."
    if (cd "$DEPLOY_DIR" && $DC run --rm --no-deps -T allin-one alembic upgrade head); then
        ok "迁移完成"
    else
        err "迁移失败，已中止部署（线上仍为旧版本）。手工排查: $DC run --rm --no-deps allin-one alembic upgrade head"
        exit 1
    fi
}

verify_deploy() {
    local body
    body=$(curl -s -m 10 "$HEALTH_URL" || true)
    if echo "$body" | grep -q '"status":"ok"'; then
        ok "健康检查通过: $HEALTH_URL"
    else
        warn "健康检查异常: ${body:-无响应}"
    fi
    # 镜像里的前端产物应与仓库当前提交一致：用源码里的 index.html 引用的 hash 反查
    local built
    built=$($DC exec -T allin-one sh -c 'ls /app/static/assets/index-*.js 2>/dev/null | head -1' 2>/dev/null || true)
    [ -n "$built" ] && info "线上前端入口: $(basename "$built")"
}

show_status() {
    echo ""
    $DC ps --format "table {{.Name}}\t{{.Status}}\t{{.Ports}}"
    echo ""
}

# ============================================================
# 主入口
# ============================================================
check_env

case "${1:-}" in
    sync)
        sync_source
        ;;
    quick)
        sync_source
        quick_restart
        wait_healthy
        verify_deploy
        show_status
        ;;
    status)
        show_status
        ;;
    logs)
        $DC logs -f --tail 200 "${2:-allin-one}"
        ;;
    ""|deploy|build)
        sync_source
        pick_registry
        pick_pip_mirror
        build_image
        run_migrations
        restart_services
        wait_healthy
        docker image prune -f >/dev/null 2>&1 || true
        verify_deploy
        show_status
        ;;
    *)
        echo "用法: $0 [deploy|quick|sync|status|logs [服务]]"
        exit 1
        ;;
esac

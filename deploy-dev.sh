#!/bin/bash
# ============================================================
# Allin-One 开发环境部署脚本（家庭服务器本机，与生产完全隔离）
#
# 链路: 主仓库 --git worktree(detached)--> 开发工作树 --rsync--> /opt/allin-one-dev
#       --docker build(allin-one:dev)--> 迁移 --up -d--> dev 容器（API 8010 / MCP 8011）
#
# 用法:
#   ./deploy-dev.sh                     # 部署主工作树当前分支（全流程）
#   ./deploy-dev.sh deploy <branch>     # 部署指定分支（本地分支 / origin 分支 / commit 均可）
#   ./deploy-dev.sh quick [branch]      # 增量：rsync + 重建应用容器（仅纯后端代码改动，同生产 quick 语义）
#   ./deploy-dev.sh sync-data           # 生产 → dev 单向数据同步（scripts/dev-sync-data.sh）
#   ./deploy-dev.sh status              # dev 容器状态
#   ./deploy-dev.sh logs [服务]         # dev 日志（默认 allin-one）
#
# 与生产部署（deploy-home-server.sh）的关系:
#   - 生产分支闸: 仅 main；dev 放行任意分支（本脚本目标恒为非生产目录，硬性校验）
#   - 不改动主工作树的分支/未提交内容——分支检出发生在独立 detached worktree
#     （/opt/allin-one-dev-src，脚本专用，勿在其中手工改代码）
#   - 镜像 tag allin-one:dev，构建/剪枝不触碰生产 allin-one:home-server
#
# 首次运行自动初始化 /opt/allin-one-dev:
#   - .env 从生产拷贝（CREDENTIAL_ENCRYPTION_KEY 必须与生产一致，否则同步来的加密凭证解不开）
#   - certs/ 从生产拷贝（rsshub TLS 用）
#   - data/ 建空目录，跑 sync-data 后才有生产数据
#
# 环境变量:
#   DEV_DIR      dev 目录（默认 /opt/allin-one-dev，禁止指向生产目录）
#   WORKTREE     开发工作树（默认 /opt/allin-one-dev-src）
#   HEALTH_URL   健康检查地址（默认 http://192.168.1.103:8010/health）
#   REGISTRY / REGISTRY_CANDIDATES / PULL_TIMEOUT / PIP_MIRROR_CANDIDATES  同生产脚本
# ============================================================
set -euo pipefail

SRC_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROD_DIR="/opt/allin-one"
DEV_DIR="${DEV_DIR:-/opt/allin-one-dev}"
WORKTREE="${WORKTREE:-/opt/allin-one-dev-src}"
COMPOSE_FILE="docker-compose.dev.yml"
DC="docker compose -f $DEV_DIR/$COMPOSE_FILE"
HEALTH_URL="${HEALTH_URL:-http://192.168.1.103:8010/health}"
PULL_TIMEOUT="${PULL_TIMEOUT:-120}"
REGISTRY_CANDIDATES="${REGISTRY_CANDIDATES-docker.1ms.run/ docker.m.daocloud.io/ }"
BASE_IMAGES="node:22-alpine docker:cli python:3.11-slim"
PIP_MIRROR_CANDIDATES="${PIP_MIRROR_CANDIDATES:-https://pypi.tuna.tsinghua.edu.cn/simple/ https://mirrors.aliyun.com/pypi/simple/ https://mirrors.cloud.tencent.com/pypi/simple/ https://repo.huaweicloud.com/repository/pypi/simple/}"
PIP_INDEX_URL=""
APP_SERVICES="allin-one allin-worker-pipeline allin-worker-scheduled allin-mcp"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()  { echo -e "${BLUE}[INFO]${NC}  $1"; }
ok()    { echo -e "${GREEN}[OK]${NC}    $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $1"; }
err()   { echo -e "${RED}[ERROR]${NC} $1"; }

# ---- 隔离闸：dev 目标永远不许是生产目录 ----
guard_not_prod() {
    local real_dev real_prod
    real_dev=$(realpath -m "$DEV_DIR")
    real_prod=$(realpath -m "$PROD_DIR")
    if [ "$real_dev" = "$real_prod" ]; then
        err "DEV_DIR 不能指向生产目录 $PROD_DIR"
        exit 1
    fi
    case "$real_dev/" in
        "$real_prod/"*) err "DEV_DIR 不能位于生产目录内部: $DEV_DIR"; exit 1 ;;
    esac
}

check_env() {
    command -v docker >/dev/null 2>&1 || { err "缺少 docker"; exit 1; }
    command -v rsync  >/dev/null 2>&1 || { err "缺少 rsync"; exit 1; }
    command -v git    >/dev/null 2>&1 || { err "缺少 git"; exit 1; }
    git -C "$SRC_REPO" rev-parse --git-dir >/dev/null 2>&1 || { err "$SRC_REPO 不是 git 仓库"; exit 1; }
}

# ---- 首次初始化 dev 目录（机器本地文件：.env / certs / data）----
init_dev_dir() {
    mkdir -p "$DEV_DIR/data"
    if [ ! -f "$DEV_DIR/.env" ]; then
        [ -f "$PROD_DIR/.env" ] || { err "生产 .env 不存在，无法初始化 dev .env: $PROD_DIR/.env"; exit 1; }
        cp "$PROD_DIR/.env" "$DEV_DIR/.env"
        chmod 600 "$DEV_DIR/.env"
        ok "已从生产拷贝 .env（密钥与生产一致，加密凭证可解；dev 数据独立）"
    fi
    if [ ! -d "$DEV_DIR/certs" ]; then
        if [ -d "$PROD_DIR/certs" ]; then
            cp -a "$PROD_DIR/certs" "$DEV_DIR/certs"
            ok "已从生产拷贝 certs/"
        else
            warn "生产 certs/ 不存在，跳过（rsshub 走代理时 TLS 可能失败）"
            mkdir -p "$DEV_DIR/certs"
        fi
    fi
}

# ---- 解析分支/commit → sha（本地分支优先，其次 origin 分支，最后原始 ref）----
resolve_ref() {
    local want="${1:-}"
    if [ -z "$want" ]; then
        want=$(git -C "$SRC_REPO" rev-parse --abbrev-ref HEAD) || { err "无法解析主工作树当前分支"; exit 1; }
    fi
    local sha
    if sha=$(git -C "$SRC_REPO" rev-parse --verify --quiet "refs/heads/$want^{commit}"); then
        :
    elif sha=$(git -C "$SRC_REPO" rev-parse --verify --quiet "refs/remotes/origin/$want^{commit}"); then
        info "'$want' 取 origin 远程分支（如需最新请先 git fetch）"
    elif sha=$(git -C "$SRC_REPO" rev-parse --verify --quiet "$want^{commit}"); then
        :
    else
        err "找不到分支/commit: '$want'（远程分支请先 git fetch origin）"
        exit 1
    fi
    echo "$sha"
}

# ---- 开发工作树（detached，不动主工作树；脚本专用，强制对齐目标 sha）----
ensure_worktree() {
    local sha="$1"
    git -C "$SRC_REPO" worktree prune
    if [ ! -d "$WORKTREE" ]; then
        info "创建开发工作树 $WORKTREE ..."
        git -C "$SRC_REPO" worktree add --detach "$WORKTREE" "$sha" >/dev/null
    else
        git -C "$WORKTREE" rev-parse --git-dir >/dev/null 2>&1 || {
            err "$WORKTREE 存在但不是有效 worktree，请手工检查后删除该目录重试"; exit 1;
        }
    fi
    git -C "$WORKTREE" checkout --detach --force --quiet "$sha"
    git -C "$WORKTREE" clean -fdq
    local head
    head=$(git -C "$WORKTREE" rev-parse HEAD)
    [ "$head" = "$sha" ] || { err "worktree HEAD 与目标不一致: $head != $sha"; exit 1; }
}

# ---- 同步源码（worktree → dev 目录；机器本地文件全部排除）----
sync_source() {
    info "同步源码 $WORKTREE -> $DEV_DIR ..."
    local changed
    changed=$(rsync -ai --delete \
        --exclude '.git' \
        --exclude '.env' \
        --exclude '.restic-password' \
        --exclude '.backup.env' \
        --exclude '.last-sync' \
        --exclude 'data' \
        --exclude 'certs' \
        --exclude 'restore' \
        --exclude '.cache' \
        --exclude '.claude' \
        --exclude '.mcp.json' \
        --exclude '.temp' \
        --exclude 'node_modules' \
        --exclude 'dist' \
        --exclude '__pycache__' \
        --exclude '.DS_Store' \
        --exclude 'fountain' \
        --exclude 'docker-compose.home-server.yml*' \
        "$WORKTREE/" "$DEV_DIR/" | grep -v '^\.d' || true)
    if [ -z "$changed" ]; then
        ok "源码无变化"
    else
        echo "$changed" | sed 's/^/        /'
        ok "已同步 $(echo "$changed" | wc -l | tr -d ' ') 个文件"
    fi
    # 基建不随分支走：compose 恒取当前仓库版本。旧分支可能不含本文件，
    # rsync --delete 会把它从 dev 目录删掉；分支只提供应用代码，拓扑由当前基建定义。
    [ -f "$SRC_REPO/$COMPOSE_FILE" ] || { err "仓库缺 $COMPOSE_FILE"; exit 1; }
    cp "$SRC_REPO/$COMPOSE_FILE" "$DEV_DIR/$COMPOSE_FILE"
    # compose 必须是 dev 版（防误用生产 compose 起同名容器）
    grep -q '^name: allin-one-dev' "$DEV_DIR/$COMPOSE_FILE" || {
        err "$DEV_DIR/$COMPOSE_FILE 不是 dev compose（name: allin-one-dev）"; exit 1;
    }
}

# ---- 镜像源 / PyPI 源探测（与生产脚本同逻辑；镜像已在本地时秒过）----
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

build_image() {
    info "构建镜像 allin-one:dev（REGISTRY='${REGISTRY}' PIP_INDEX_URL='${PIP_INDEX_URL:-默认}'）..."
    local extra_args=()
    [ -n "$PIP_INDEX_URL" ] && extra_args+=(--build-arg "PIP_INDEX_URL=${PIP_INDEX_URL}")
    (cd "$DEV_DIR" && DOCKER_BUILDKIT=1 $DC build --build-arg "REGISTRY=${REGISTRY}" "${extra_args[@]}" allin-one)
    ok "镜像构建完成"
}

# ---- postgres 先行（首次部署时迁移需要库已就绪）----
# 等容器 healthcheck 报 healthy 而非 pg_isready：全新卷 initdb 会先起临时服务器
# （pg_isready 提前返回真），healthcheck 首探在 ~10s 后，届时最终服务器已就绪。
ensure_postgres() {
    (cd "$DEV_DIR" && $DC up -d postgres)
    local i status
    for i in $(seq 1 45); do
        status=$(docker inspect -f '{{.State.Health.Status}}' allin-dev-postgres 2>/dev/null || echo "")
        if [ "$status" = "healthy" ]; then
            if docker exec allin-dev-postgres psql -U postgres -Atc "SELECT 1 FROM pg_database WHERE datname='allinone'" 2>/dev/null | grep -q 1; then
                ok "dev postgres 就绪（allinone 库存在）"
                return 0
            fi
        fi
        sleep 2
    done
    err "dev postgres 90s 内未就绪（health=$status）"
    exit 1
}

# ---- 迁移先于切换（与生产同语义：新镜像一次性容器跑迁移，失败则不切换）----
run_migrations() {
    info "执行数据库迁移（dev 镜像、一次性容器）..."
    if (cd "$DEV_DIR" && $DC run --rm --no-deps -T allin-one alembic upgrade head); then
        ok "迁移完成"
    else
        err "迁移失败，已中止（dev 应用容器未切换）。排查: cd $DEV_DIR && $DC run --rm --no-deps allin-one alembic upgrade head"
        exit 1
    fi
}

restart_services() {
    info "重建 dev 容器..."
    (cd "$DEV_DIR" && $DC up -d)
    ok "dev 容器已更新"
}

quick_restart() {
    info "增量重启 dev 应用容器（代码经只读卷挂载，跳过镜像构建）..."
    (cd "$DEV_DIR" && $DC up -d --no-deps --force-recreate $APP_SERVICES)
    ok "dev 应用容器已更新"
}

wait_healthy() {
    info "等待 dev allin-one 健康..."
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

verify_deploy() {
    local body
    body=$(curl -s -m 10 "$HEALTH_URL" || true)
    if echo "$body" | grep -q '"status":"ok"'; then
        ok "健康检查通过: $HEALTH_URL"
    else
        warn "健康检查异常: ${body:-无响应}"
    fi
}

show_status() {
    echo ""
    $DC ps --format "table {{.Name}}\t{{.Status}}\t{{.Ports}}"
    echo ""
    if [ -f "$DEV_DIR/.last-sync" ]; then
        info "最近数据同步: $(cat "$DEV_DIR/.last-sync")"
    else
        info "尚未同步生产数据（./deploy-dev.sh sync-data）"
    fi
}

show_branch() {
    local sha="$1"
    info "部署目标: $(git -C "$SRC_REPO" log -1 --format='%h %s' "$sha")"
}

# ============================================================
# 主入口
# ============================================================
check_env
guard_not_prod

case "${1:-deploy}" in
    deploy|build|"")
        sha=$(resolve_ref "${2:-}")
        show_branch "$sha"
        init_dev_dir
        ensure_worktree "$sha"
        sync_source
        pick_registry
        pick_pip_mirror
        build_image
        ensure_postgres
        run_migrations
        restart_services
        wait_healthy
        docker image prune -f >/dev/null 2>&1 || true
        verify_deploy
        show_status
        ;;
    quick)
        if [ -n "${2:-}" ]; then
            sha=$(resolve_ref "$2")
            show_branch "$sha"
            ensure_worktree "$sha"
        else
            [ -d "$WORKTREE" ] || { err "尚无开发工作树，请先跑 ./deploy-dev.sh [branch]"; exit 1; }
            info "quick 未指定分支，沿用工作树当前 HEAD: $(git -C "$WORKTREE" log -1 --format='%h %s')"
        fi
        docker image inspect allin-one:dev >/dev/null 2>&1 || { err "缺镜像 allin-one:dev，请先跑 ./deploy-dev.sh [branch]"; exit 1; }
        init_dev_dir
        sync_source
        ensure_postgres
        quick_restart
        wait_healthy
        verify_deploy
        show_status
        ;;
    sync-data)
        exec bash "$SRC_REPO/scripts/dev-sync-data.sh"
        ;;
    status)
        [ -f "$DEV_DIR/$COMPOSE_FILE" ] || { err "dev 尚未部署（缺 $DEV_DIR/$COMPOSE_FILE）"; exit 1; }
        show_status
        ;;
    logs)
        [ -f "$DEV_DIR/$COMPOSE_FILE" ] || { err "dev 尚未部署"; exit 1; }
        $DC logs -f --tail 200 "${2:-allin-one}"
        ;;
    *)
        echo "用法: $0 [deploy [branch]|quick [branch]|sync-data|status|logs [服务]]"
        exit 1
        ;;
esac

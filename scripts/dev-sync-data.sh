#!/usr/bin/env bash
# ============================================================
# dev-sync-data.sh — 生产 → 开发环境 单向数据同步（手动触发）
#
# 用法:
#   scripts/dev-sync-data.sh        # 或 ./deploy-dev.sh sync-data
#
# 单向保证（开发过程不动正式环境数据）:
#   - 对生产只做只读操作: pg_dump（allin-postgres）、rsync 源（/opt/allin-one/data）
#   - 一切写操作只落在 dev: allin-dev-postgres 的 allinone 库、/opt/allin-one-dev/data
#   - 硬性校验 DEV_DIR != PROD_DIR；本脚本不含任何指向生产库的写命令
#
# 流程:
#   1. pg_dump -Fc 生产库（只读）→ 暂存目录，校验可解析
#   2. 停 dev 应用容器（API/两 worker/MCP；dev postgres 保持运行）
#   3. DROP + CREATE dev 库（template0，locale 与生产一致）→ pg_restore
#   4. rsync 生产 data/ → dev data/（--delete，排 logs/export，与备份口径一致）
#   5. 消毒（只写 dev 库）:
#      a. Songloft 凭证 base_url 置空 —— dev 的音乐收藏/元数据编辑/删除写穿
#         会显式 400（"凭证缺少 base_url"），绝不写真实 Songloft
#      b. source_configs.schedule_enabled 全部置 false —— dev 不自动采集
#         （防双份抓取与双份 LLM 消耗；手动采集不受影响，dev UI 可重新启用）
#      c. 清空 Procrastinate 待执行任务（todo/doing）—— dev 不重放生产队列
#   6. 用 dev 镜像跑 alembic upgrade head（分支迁移可能领先生产快照）
#   7. 启动 dev 应用容器 → 健康检查 → 行数比对 → 写 .last-sync
#
# 注意: 每次同步重建 dev 库，dev 里自造的测试数据会被冲掉。
# Emby 自动同步只读（GET-only 红线），保留不动。
# ============================================================
set -euo pipefail

PROD_DIR="${PROD_DIR:-/opt/allin-one}"
DEV_DIR="${DEV_DIR:-/opt/allin-one-dev}"
PG_PROD="${PG_PROD:-allin-postgres}"
PG_DEV="${PG_DEV:-allin-dev-postgres}"
PG_USER="allinone"
PG_DB="allinone"
STAGING="${STAGING:-/var/backups/allin-one-dev}"
COMPOSE_FILE="docker-compose.dev.yml"
DC="docker compose -f $DEV_DIR/$COMPOSE_FILE"
HEALTH_URL="${HEALTH_URL:-http://192.168.1.103:8010/health}"
APP_CONTAINERS="allin-dev allin-dev-worker-pipeline allin-dev-worker-scheduled allin-dev-mcp"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()  { echo -e "${BLUE}[INFO]${NC}  $1"; }
ok()    { echo -e "${GREEN}[OK]${NC}    $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $1"; }
err()   { echo -e "${RED}[ERROR]${NC} $1"; }
die()   { err "$*"; exit 1; }

trap 'err "同步失败：dev 应用容器可能处于停止状态、dev 库可能不完整。修复后重跑 sync-data。生产环境未被写入。"' ERR

# ---- 前置校验 ----
preflight() {
    command -v docker >/dev/null || die "缺少 docker"
    command -v rsync  >/dev/null || die "缺少 rsync"
    command -v flock  >/dev/null || die "缺少 flock（util-linux）"
    local real_dev real_prod
    real_dev=$(realpath -m "$DEV_DIR"); real_prod=$(realpath -m "$PROD_DIR")
    [ "$real_dev" != "$real_prod" ] || die "DEV_DIR 不能是生产目录"
    case "$real_dev/" in "$real_prod/"*) die "DEV_DIR 不能位于生产目录内部" ;; esac
    [ -f "$DEV_DIR/$COMPOSE_FILE" ] || die "dev 尚未部署（缺 $DEV_DIR/$COMPOSE_FILE），先跑 ./deploy-dev.sh"
    docker image inspect allin-one:dev >/dev/null 2>&1 || die "缺镜像 allin-one:dev，先跑 ./deploy-dev.sh"
    [ "$(docker inspect -f '{{.State.Running}}' "$PG_PROD" 2>/dev/null)" = "true" ] || die "生产 postgres 未在运行: $PG_PROD"
    [ "$(docker inspect -f '{{.State.Running}}' "$PG_DEV" 2>/dev/null)" = "true" ] || die "dev postgres 未在运行: $PG_DEV（先跑 ./deploy-dev.sh）"
    mkdir -p "$STAGING"; chmod 700 "$STAGING"
    exec 9>"$STAGING/.lock"
    flock -n 9 || die "另一个同步正在进行（$STAGING/.lock）"
}

psql_prod() { docker exec "$PG_PROD" psql -U "$PG_USER" -d "$PG_DB" -Atc "$1"; }
psql_dev()  { docker exec "$PG_DEV"  psql -U "$PG_USER" -d "$PG_DB" -Atc "$1"; }

# ---- 1. 只读导出生产库 ----
dump_prod() {
    local dump="$STAGING/$PG_DB.dump"
    info "pg_dump 生产库（只读）→ $dump"
    docker exec "$PG_PROD" pg_dump -Fc -U "$PG_USER" "$PG_DB" > "$dump.tmp"
    mv "$dump.tmp" "$dump"
    docker exec -i "$PG_PROD" pg_restore --list < "$dump" >/dev/null || die "dump 无法被 pg_restore 解析"
    ok "dump $(du -h "$dump" | cut -f1)"
}

# ---- 2. 停 dev 应用容器 ----
stop_dev_apps() {
    local c
    for c in $APP_CONTAINERS; do
        if docker inspect "$c" >/dev/null 2>&1; then
            docker stop "$c" >/dev/null
        fi
    done
    ok "dev 应用容器已停止（postgres 保持运行）"
}

# ---- 3. 重建 dev 库并恢复 ----
restore_dev_db() {
    info "重建 dev 库（DROP + CREATE，template0 / en_US.utf8 与生产一致）"
    docker exec "$PG_DEV" psql -U postgres -v ON_ERROR_STOP=1 \
        -c "DROP DATABASE IF EXISTS $PG_DB WITH (FORCE)" \
        -c "CREATE DATABASE $PG_DB OWNER $PG_USER TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'en_US.utf8' LC_CTYPE 'en_US.utf8'"
    info "pg_restore → dev 库"
    docker exec -i "$PG_DEV" pg_restore -U "$PG_USER" -d "$PG_DB" --no-owner --exit-on-error < "$STAGING/$PG_DB.dump"
    ok "dev 库恢复完成"
}

# ---- 4. 单向 rsync 数据目录 ----
sync_files() {
    info "rsync $PROD_DIR/data/ → $DEV_DIR/data/（排 logs/export）"
    mkdir -p "$DEV_DIR/data"
    rsync -a --delete --exclude 'logs' --exclude 'export' "$PROD_DIR/data/" "$DEV_DIR/data/"
    ok "data/ 同步完成 $(du -sh "$DEV_DIR/data" | cut -f1)"
}

# ---- 5. 消毒（只写 dev 库）----
sanitize_dev_db() {
    info "消毒 dev 库：Songloft base_url 置空 / 禁用定时采集 / 清空待执行队列"
    docker exec -i "$PG_DEV" psql -U postgres -d "$PG_DB" -v ON_ERROR_STOP=1 <<'SQL'
-- a. Songloft 写穿断链：base_url 置空后 _get_client 显式 400，dev 操作绝不写真实 Songloft
UPDATE platform_credentials pc
SET extra_info = jsonb_set(COALESCE(pc.extra_info, '{}'::jsonb), '{base_url}', '""'::jsonb)
FROM source_configs sc
WHERE sc.credential_id = pc.id
  AND sc.source_type = 'sync.songloft';

-- b. 禁用定时采集（手动采集不受影响；dev UI 重新启用源时会恢复 schedule_enabled）
UPDATE source_configs SET schedule_enabled = false WHERE schedule_enabled;

-- c. 清空待执行队列（先删 periodic defers，外键无级联）
DELETE FROM procrastinate_periodic_defers
 WHERE job_id IN (SELECT id FROM procrastinate_jobs WHERE status IN ('todo', 'doing'));
DELETE FROM procrastinate_jobs WHERE status IN ('todo', 'doing');
SQL
    # 断言消毒生效
    local n_sched n_todo sl_url
    n_sched=$(psql_dev "SELECT count(*) FROM source_configs WHERE schedule_enabled")
    n_todo=$(psql_dev "SELECT count(*) FROM procrastinate_jobs WHERE status IN ('todo','doing')")
    sl_url=$(psql_dev "SELECT COALESCE(pc.extra_info->>'base_url','<null>') FROM source_configs sc JOIN platform_credentials pc ON sc.credential_id=pc.id WHERE sc.source_type='sync.songloft'")
    [ "$n_sched" = "0" ] || die "消毒失败：仍有 $n_sched 个源 schedule_enabled=true"
    [ "$n_todo" = "0" ]  || die "消毒失败：仍有 $n_todo 个待执行任务"
    [ -z "$sl_url" ] || [ "$sl_url" = "<null>" ] || die "消毒失败：Songloft base_url 仍为 '$sl_url'"
    ok "消毒断言通过（schedule_enabled=0 / 待执行任务=0 / Songloft base_url 已置空）"
}

# ---- 6. dev 分支迁移 ----
run_migrations() {
    info "alembic upgrade head（dev 镜像，一次性容器）"
    (cd "$DEV_DIR" && $DC run --rm --no-deps -T allin-one alembic upgrade head)
    ok "迁移完成"
}

# ---- 7. 启动 + 验证 ----
start_and_verify() {
    info "启动 dev 应用容器..."
    (cd "$DEV_DIR" && $DC up -d)
    local i body
    for i in $(seq 1 45); do
        body=$(curl -s -m 5 "$HEALTH_URL" || true)
        if echo "$body" | grep -q '"status":"ok"'; then
            ok "dev 健康检查通过: $HEALTH_URL"
            break
        fi
        [ "$i" = "45" ] && die "90s 内 dev 未通过健康检查（${body:-无响应}）"
        sleep 2
    done

    info "行数比对（生产只读 vs dev）:"
    local t prod_n dev_n mismatch=0
    for t in content_items item_events source_configs; do
        prod_n=$(psql_prod "SELECT count(*) FROM $t")
        dev_n=$(psql_dev "SELECT count(*) FROM $t")
        if [ "$prod_n" = "$dev_n" ]; then
            printf '        %-16s prod=%-8s dev=%-8s ✓\n' "$t" "$prod_n" "$dev_n"
        else
            printf '        %-16s prod=%-8s dev=%-8s ✗ 不一致\n' "$t" "$prod_n" "$dev_n"
            mismatch=1
        fi
    done
    [ "$mismatch" = "0" ] || warn "行数不一致——迁移可能改动了数据，请人工核对"

    printf '%s dump=%s content_items=%s\n' \
        "$(date '+%F %T %z')" "$(du -h "$STAGING/$PG_DB.dump" | cut -f1)" "$(psql_dev "SELECT count(*) FROM content_items")" \
        > "$DEV_DIR/.last-sync"
    date -u +%FT%TZ > "$STAGING/last-success"
    ok "同步完成，元信息已写 $DEV_DIR/.last-sync"
}

preflight
warn "即将重建 dev 库：dev 里自造的测试数据会被生产快照覆盖（生产只读，不受影响）"
dump_prod
stop_dev_apps
restore_dev_db
sync_files
sanitize_dev_db
run_migrations
start_and_verify

#!/usr/bin/env bash
# 包装执行 verify_rebuild.py（在家庭服务器宿主机调用，直接复用 compose 的 DATABASE_URL 与挂载）
set -euo pipefail

V1_SNAP_DB="${V1_SNAP_DB:-allinone_v1_snap}"
V1_DATA_DIR="${V1_DATA_DIR:-/opt/allin-one/data}"
REPO_DIR="${REPO_DIR:-/opt/allin-one-v2}"
COMPOSE_FILE="${COMPOSE_FILE:-${REPO_DIR}/docker-compose.v2.yml}"
SERVICE_NAME="${SERVICE_NAME:-allin-one-v2}"
EXPECT_ARCHIVE="${EXPECT_ARCHIVE:-0}"
EXPECT_APPLE_NOTES="${EXPECT_APPLE_NOTES:-0}"
EXPECT_ASSETS_FILES="${EXPECT_ASSETS_FILES:-0}"
REPORT_OUT="${REPORT_OUT:-}"

PG_PW=$(grep '^POSTGRES_PASSWORD=' "${REPO_DIR}/.env" | cut -d= -f2)
PG_HOST="${PG_HOST:-postgres-v2}"

EXTRA_ARGS=()
[ "$EXPECT_ARCHIVE" -gt 0 ] && EXTRA_ARGS+=(--expect-archive "$EXPECT_ARCHIVE")
[ "$EXPECT_APPLE_NOTES" -gt 0 ] && EXTRA_ARGS+=(--expect-apple-notes "$EXPECT_APPLE_NOTES")
[ "$EXPECT_ASSETS_FILES" -gt 0 ] && EXTRA_ARGS+=(--expect-assets-files "$EXPECT_ASSETS_FILES")
[ -n "$REPORT_OUT" ] && EXTRA_ARGS+=(--report-out "$REPORT_OUT")

docker compose -f "${COMPOSE_FILE}" run --rm --no-deps -T \
  -v "${REPO_DIR}:/repo:ro" \
  -v "${V1_DATA_DIR}:/v1_data:ro" \
  "${SERVICE_NAME}" \
  python /repo/scripts/verify/rebuild/verify_rebuild.py \
    --v1-db-url "postgresql://postgres:${PG_PW}@${PG_HOST}:5432/${V1_SNAP_DB}" \
    --v1-data-dir "/v1_data" \
    "${EXTRA_ARGS[@]}" < /dev/null

# 基础镜像仓库前缀（含结尾斜杠）。国内默认走 docker.1ms.run；某个镜像源拉不动时
# 由部署脚本探测可用源后通过 --build-arg REGISTRY=... 覆盖，留空则直连 Docker Hub
ARG REGISTRY=docker.1ms.run/

# ============================================
# Stage 1: Build Frontend
# ============================================
FROM ${REGISTRY}node:22-alpine AS frontend-builder

# 配置阿里云 Alpine 镜像源
RUN sed -i 's/dl-cdn.alpinelinux.org/mirrors.aliyun.com/g' /etc/apk/repositories

WORKDIR /app/frontend

# 配置淘宝 npm 镜像源
RUN npm config set registry https://registry.npmmirror.com

# Copy package files
COPY frontend/package*.json ./

# Install dependencies
RUN --mount=type=cache,target=/root/.npm npm ci

# Copy frontend source
COPY frontend/ ./

# Build frontend
RUN npm run build

# ============================================
# Stage 2: Docker CLI (for RSSHub container management)
# ============================================
FROM ${REGISTRY}docker:cli AS docker-cli

# ============================================
# Stage 3: Backend Runtime
# ============================================
FROM ${REGISTRY}python:3.11-slim

# 配置阿里云 Debian 镜像源
RUN sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/debian.sources && \
    sed -i 's/security.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/debian.sources

WORKDIR /app

# Install system dependencies (FFmpeg for video processing)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Docker CLI (for RSSHub container management via docker.sock)
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins

# PyPI 镜像源（默认阿里云；全量部署时 deploy-home-server.sh 探测最快源经 --build-arg 覆盖）
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
RUN pip config set global.index-url ${PIP_INDEX_URL}

# Copy backend requirements（声明层 + 锁文件）
COPY backend/requirements.txt backend/requirements.lock.txt ./

# Install Python dependencies —— 锁文件为安装权威（全锁版、可复现、与生产 DB schema 匹配）。
# 2026-12-15 事故：宽松范围把 procrastinate 漂移到 3.12（要求 lock_mode 列），worker 崩溃循环；
# 锁文件 3.9.0 为已知可用。requirements.txt 仍是直接依赖声明层，维护约定见其头部。
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.lock.txt

# Copy backend code
COPY backend/ ./

# Copy frontend build from stage 1
COPY --from=frontend-builder /app/frontend/dist ./static

# Create data directories
RUN mkdir -p data/db data/blobs data/export data/reports data/logs

# Expose port
EXPOSE 8000

# Default command (can be overridden in docker-compose)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# Scripts Directory

Centralized location for all project scripts and utilities.

## Directory Structure

```
scripts/
├── init/         # Initialization scripts (database setup, etc.)
│   └── init-databases.sql   # PostgreSQL database and user creation
├── migration/    # Data migration scripts
│   ├── migrate_sqlite_to_pg.py  # SQLite to PostgreSQL migration
│   ├── rehash_title_dedup.py    # 重算 ContentItem title_hash
│   ├── import_the_one_markdown.py  # the-one archive/journal/_assets 批量幂等导入
│   ├── doc_meta_extract.py      # archive 文档作者/发布时间提取（导入与回填共享）
│   ├── backfill_doc_metadata.py # 回填 12-13 批次导入文档的作者/时间（幂等重导入回写）
│   └── sync-data.sh             # 本地到远程数据同步
├── verify/       # Validation and verification scripts
│   ├── timezone/       # Time zone related verification scripts
│   └── financial_data/ # 蚂蚁 financial-data API 探针 + 新旧数据源对拍
│   └── drift/          # 模型 / 真实库 / 文档 三方漂移检查（check.sh；--write 重新生成 system_design.md 的表结构段）
├── utils/        # Reusable utility scripts
│   └── logs.sh                  # 远程服务器日志查看工具
├── apple-books-sync.py          # Apple Books 同步脚本
├── bilibili-sync.py             # B站视频同步脚本
├── wechat-read-sync.py          # 微信读书同步脚本
├── dev-sync-data.sh             # 生产 → dev 单向数据同步（deploy-dev.sh sync-data 调用）
├── com.allinone.apple-books-sync.plist  # macOS LaunchAgent (定时触发 apple-books-sync)
└── README.md     # This file
```

## Organization Guidelines

### Initialization Scripts (`init/`)
Scripts for setting up fresh environments.

- **Purpose**: Database initialization, service setup
- **Lifecycle**: Long-term, version controlled
- **Example**: `init/init-databases.sql` - creates PostgreSQL users and databases

### Migration Scripts (`migration/`)
Scripts for data migration or schema changes.

- **Purpose**: One-time migrations or database transformations
- **Lifecycle**: Keep for historical reference
- **Example**: `migration/migrate_sqlite_to_pg.py` - migrates from SQLite to PostgreSQL

### Verification Scripts (`verify/`)
Temporary scripts for validating specific features or bug fixes.

- **Purpose**: One-time or regression testing
- **Lifecycle**: May be deleted after validation or kept for regression tests
- **Example**: `verify/timezone/verify_timezone.py` - validates timezone boundary calculations
- **Example**: `verify/financial_data/probe_api.py` - Phase 0 探针，验证蚂蚁 financial-data API 的 symbol 格式/字段单位/宏观 indicator_code，切换主数据源前必须先跑通
- **Example**: `verify/financial_data/verify_parity.py` - 新旧金融数据源（蚂蚁 vs akshare/雪球）数值对拍，宏观指标偏差 <1% 才允许固化进 seed

### Utility Scripts (`utils/`)
Reusable helper scripts for development or maintenance.

- **Purpose**: Long-term useful tools
- **Example**: `utils/logs.sh` - remote server log viewer
- **Example**: `utils/check-doc-drift.sh` - Claude Code Stop hook，检测代码变更但无文档更新时提醒同步

### Dev Environment Sync (`dev-sync-data.sh`)
One-way production → dev data sync for the isolated dev instance (`/opt/allin-one-dev`, see `deploy-dev.sh` and root `CLAUDE.md`「开发环境」).

- **Direction**: production is read-only (`pg_dump` on `allin-postgres`, rsync source `/opt/allin-one/data`); all writes land on dev (`allin-dev-postgres`, `/opt/allin-one-dev/data`). Refuses to run if `DEV_DIR` equals/inside the production dir.
- **Flow**: dump → stop dev app containers → drop/recreate dev DB → restore → rsync `data/` (excl. logs/export) → sanitize (blank Songloft `base_url`, disable `schedule_enabled`, clear pending Procrastinate jobs) → dev-image migrations → start → row-count comparison → `.last-sync`.
- **Trigger**: manual only (`./deploy-dev.sh sync-data`); no timer by user decision. Each run rebuilds the dev DB — dev-local test data is wiped.

### Sync Scripts (root level)
External data sync scripts that push data to the backend via HTTP API.

- **Purpose**: Sync personal data from external platforms (Bilibili, WeChat Read, Apple Books)
- **Dependencies**: Only `httpx` (no backend environment needed)
- **Example**: `bilibili-sync.py` - syncs Bilibili favorites/history via `/api/video/sync`
- `com.allinone.apple-books-sync.plist` is a macOS LaunchAgent config for scheduling `apple-books-sync.py`

## Temporary Files

For purely temporary files (drafts, test data, one-off experiments), use the `.temp/` directory at project root:

```bash
.temp/  # Ignored by git, never committed
```

## Usage Examples

```bash
# Run timezone verification
python3 scripts/verify/timezone/verify_timezone.py

# Run financial data source probe/parity checks (需 FINANCIAL_DATA_API_KEY)
python3 scripts/verify/financial_data/probe_api.py
python3 scripts/verify/financial_data/verify_parity.py

# Run database migration (from project root)
python3 scripts/migration/migrate_sqlite_to_pg.py

# Database initialization (automatically run by Docker)
# See docker-compose.remote.yml for usage

# Sync external data
python3 scripts/bilibili-sync.py --mode=incremental
python3 scripts/wechat-read-sync.py --mode=incremental
python3 scripts/apple-books-sync.py

# Add new verification script
mkdir -p scripts/verify/feature-name
touch scripts/verify/feature-name/verify_feature.py
```

## Best Practices

1. **Use descriptive names**: Script names should clearly indicate their purpose
2. **Add documentation**: Include comments or docstrings explaining what the script does
3. **Keep it organized**: Place scripts in appropriate subdirectories
4. **Version control**: Commit scripts that have long-term value, use `.temp/` for throwaway files
5. **Dependencies**: Document any special dependencies in the script header or this README

"""文件上传采集器 — 扫描上传目录中的新文件并经 Blob 接口落地为 file 条目"""

import hashlib
import logging
import mimetypes
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.content import Asset, ContentItem, PipelineItemStatus, SourceConfig
from app.models.kinds import ContentKind
from app.services.blob_store import land_asset_from_file
from app.services.collectors.base import BaseCollector
from app.services.collectors.utils import coerce_config

logger = logging.getLogger(__name__)

_TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".html", ".xml"}


class FileUploadCollector(BaseCollector):
    """扫描上传目录，将新文件注册为 kind=file 且本体全部 landed（LIBRARY 离线保证，D34）"""

    async def collect(self, source: SourceConfig, db: Session) -> list[ContentItem]:
        config = coerce_config(source.config_json)
        upload_dir = config.get("upload_dir") or os.path.join(settings.DATA_DIR, "uploads", source.id)
        extensions = config.get("extensions")
        read_text = config.get("read_text", True)

        upload_path = Path(upload_dir)
        if not upload_path.exists():
            upload_path.mkdir(parents=True, exist_ok=True)
            return []

        new_items: list[ContentItem] = []
        for file_path in upload_path.iterdir():
            if not file_path.is_file():
                continue
            ext = file_path.suffix.lower()
            if extensions and ext not in extensions:
                continue

            stat = file_path.stat()
            external_id = hashlib.md5(
                f"{file_path.name}:{stat.st_size}:{stat.st_mtime}".encode()
            ).hexdigest()

            body_text = None
            raw_data = {"filename": file_path.name, "size": stat.st_size}
            if read_text and ext in _TEXT_EXTENSIONS:
                try:
                    body_text = file_path.read_text(encoding="utf-8", errors="replace")[:50000]
                except Exception as e:
                    logger.warning(f"[FileUploadCollector] Failed to read {file_path}: {e}")

            item = ContentItem(
                kind=ContentKind.FILE.value,
                source_id=source.id,
                title=file_path.name[:500],
                external_id=external_id,
                raw_data=raw_data,
                body=body_text,
                pipeline_status=PipelineItemStatus.READY.value,
                published_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).replace(tzinfo=None),
            )
            try:
                with db.begin_nested():
                    db.add(item)
                    db.flush()
                    asset = Asset(
                        content_id=item.id,
                        role="file",
                        filename=file_path.name,
                        mime=mimetypes.guess_type(file_path.name)[0] or "application/octet-stream",
                        state="referenced",
                    )
                    db.add(asset)
                    db.flush()
                    land_asset_from_file(db, asset, file_path)
                new_items.append(item)
            except IntegrityError:
                pass

        if new_items:
            db.commit()
        logger.info(f"[FileUploadCollector] {source.name}: {len(new_items)} new files")
        return new_items

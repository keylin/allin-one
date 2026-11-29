"""收藏晋升与重试后台任务（D7, D16）"""

import logging

import procrastinate

import app.models  # noqa: F401
from app.core.database import SessionLocal
from app.services.promotion import execute_promotion, execute_video_file_download
from app.tasks.procrastinate_app import proc_app

logger = logging.getLogger(__name__)


@proc_app.task(
    queue="pipeline",
    retry=procrastinate.RetryStrategy(max_attempts=3, wait=300),
)
def run_post_promotion(doc_id: str):
    """执行一条晋升 `doc` 条目的全文抓取、资源落地与图片路径改写"""
    with SessionLocal() as db:
        ok, reason = execute_promotion(db, doc_id)
        if not ok:
            logger.warning(f"[promotion_task] doc={doc_id} incomplete: {reason}")
        else:
            logger.info(f"[promotion_task] doc={doc_id} promotion completed")


@proc_app.task(
    queue="pipeline",
    retry=procrastinate.RetryStrategy(max_attempts=2, wait=120),
)
def run_video_file_download(content_id: str):
    """执行手动视频下载 (`kind=file`) 的异步资源落地"""
    with SessionLocal() as db:
        ok, reason = execute_video_file_download(db, content_id)
        if not ok:
            logger.warning(f"[video_download_task] content={content_id} failed: {reason}")
        else:
            logger.info(f"[video_download_task] content={content_id} completed")

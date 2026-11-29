"""Content / Asset / ItemState 请求与响应模型（v2 模型）"""

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict


class AssetSummary(BaseModel):
    """资源轻量摘要（不含 data bytea 本体）"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    role: str                          # cover / poster / inline / enclosure / file
    source_url: Optional[str] = None
    filename: Optional[str] = None
    mime: Optional[str] = None
    size: Optional[int] = None
    state: str = "referenced"          # referenced / landed
    sha256: Optional[str] = None
    meta: Any = None
    url: Optional[str] = None          # landed -> /api/assets/{id}，referenced -> source_url


class ItemStateSummary(BaseModel):
    """条目投影表态与观测状态摘要"""

    model_config = ConfigDict(from_attributes=True)

    status: Optional[str] = None
    rating: Optional[int] = None
    favorited_at: Optional[datetime] = None
    lead_at: Optional[datetime] = None
    note: Optional[str] = None
    tags: list[str] = []
    marked_at: Optional[datetime] = None
    progress: Optional[float] = None
    extra: Any = None


class ContentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_id: Optional[str] = None
    source_name: Optional[str] = None
    capture_id: Optional[str] = None
    kind: str = "post"
    title: str
    external_id: str
    url: Optional[str] = None
    author: Optional[str] = None
    pipeline_status: str = "pending"
    published_at: Optional[datetime] = None
    collected_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # 从 item_states / item_links 组装的便捷视图字段
    state: Optional[ItemStateSummary] = None
    is_favorited: bool = False
    favorited_at: Optional[datetime] = None
    is_lead: bool = False
    lead_at: Optional[datetime] = None
    is_unread: bool = True
    user_note: Optional[str] = None
    promoted_doc_id: Optional[str] = None

    # 列表摘要与资源视图
    summary_text: Optional[str] = None
    tags: Optional[list[str]] = None
    sentiment: Optional[str] = None
    has_thumbnail: bool = False
    cover_url: Optional[str] = None
    content_type: str = "text"         # video / audio / image / text（前端卡片渲染提示，非 kind）
    assets: list[AssetSummary] = []


class ContentDetailResponse(ContentResponse):
    raw_data: Any = None
    body: Optional[str] = None
    analysis_result: Any = None
    title_hash: Optional[int] = None
    derived_from_id: Optional[str] = None


class ContentNoteUpdate(BaseModel):
    user_note: Optional[str] = None


class ContentBatchDelete(BaseModel):
    ids: list[str]


class ContentSubmit(BaseModel):
    """用户主动提交文本内容（备忘 / 笔记）"""

    source_id: Optional[str] = None
    title: Optional[str] = None
    content: Optional[str] = None
    url: Optional[str] = None
    kind: Optional[str] = None
    pipeline_template_id: Optional[str] = None


class ContentSubmitResponse(BaseModel):
    content_id: str
    pipeline_execution_id: Optional[str] = None

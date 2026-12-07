"""核心业务表与采集运行记录 ORM 模型（v2 数据模型）

八张业务表（docs/design_data_model.md §4，the-one `_spec/goal/30-模型.md` §1.2）:
  1. source_configs   来源
  2. captures         原件（关于我的数据的原始载荷，本体存 data/blobs/<sha256>）
  3. content_items    东西（只管「它是什么」，不含态度与阅读计数列）
  4. assets           资源（referenced -> landed；<5MB 进 data bytea，>=5MB 进 data/blobs/<sha256>）
  5. item_states      状态（每东西一行：表态为事件投影，观测为最新观测值）
  6. item_events      事件（只追加，唯一真相；支持 amend / retract 更正）
  7. item_links       关系（derived_from / duplicate_of）
  8. data_points      时序点（没有主语的序列）

外加采集调度运行表:
  - collection_records
"""

from __future__ import annotations

import uuid
from enum import Enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DDL,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.core.time import utcnow
from app.models.kinds import ContentKind, in_feed_kinds
from app.models.source_types import (  # noqa: F401  兼容既有导入
    Runner,
    SourceCategory,
    SourceType,
    default_kind_for_source_type,
    get_source_category,
)


class PipelineItemStatus(str, Enum):
    """条目在反射流水线中的处理状态（content_items.pipeline_status）"""

    PENDING = "pending"        # 已采集原始数据，尚未处理
    PROCESSING = "processing"  # 流水线处理中
    READY = "ready"            # 无需后置流水线，直接可用
    ANALYZED = "analyzed"      # 流水线处理完成
    FAILED = "failed"          # 流水线处理失败


# 兼容旧名导入
ContentStatus = PipelineItemStatus


def _uuid() -> str:
    return uuid.uuid4().hex


class SourceConfig(Base):
    """数据源配置 —— 只关心「从哪获取信息」"""

    __tablename__ = "source_configs"

    id = Column(String, primary_key=True, default=_uuid)
    name = Column(String, nullable=False)
    source_type = Column(String, nullable=False)
    url = Column(String)
    description = Column(Text)

    # 调度
    schedule_enabled = Column(Boolean, default=True)
    schedule_mode = Column(String, nullable=False, default="auto", server_default="auto")
    schedule_interval_override = Column(Integer, nullable=True)
    calculated_interval = Column(Integer, nullable=True)
    next_collection_at = Column(DateTime, nullable=True)

    # 周期与热点分析
    periodicity_data = Column(JSONB, nullable=True)
    periodicity_updated_at = Column(DateTime, nullable=True)
    hotspot_level = Column(String, nullable=True)
    hotspot_detected_at = Column(DateTime, nullable=True)

    # 配置与凭证绑定
    config_json = Column(JSONB)
    credential_id = Column(
        String, ForeignKey("platform_credentials.id", ondelete="SET NULL"), nullable=True
    )

    # 保留策略覆盖
    auto_cleanup_enabled = Column(Boolean, default=False)
    retention_days = Column(Integer, nullable=True)

    # 运行态
    last_collected_at = Column(DateTime, nullable=True)
    consecutive_failures = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    # Relationships
    content_items = relationship("ContentItem", back_populates="source")
    captures = relationship("Capture", back_populates="source")
    collection_records = relationship(
        "CollectionRecord", back_populates="source", cascade="all, delete-orphan"
    )
    data_points = relationship(
        "DataPoint", back_populates="source", cascade="all, delete-orphan"
    )
    credential = relationship("PlatformCredential", back_populates="sources")

    __table_args__ = (
        Index("ix_source_credential_id", "credential_id"),
        Index("ix_source_next_collection", "is_active", "schedule_enabled", "next_collection_at"),
    )


class Capture(Base):
    """采集原件 —— 关于我的数据的原始同步/推送载荷（本体位于 data/blobs/<sha256>）"""

    __tablename__ = "captures"

    id = Column(String, primary_key=True, default=_uuid)
    source_id = Column(
        String, ForeignKey("source_configs.id", ondelete="SET NULL"), nullable=True
    )
    captured_at = Column(DateTime, nullable=False, default=utcnow)
    sha256 = Column(String(64), nullable=False)
    mime = Column(String, nullable=False, default="application/json")
    size = Column(BigInteger, nullable=False)

    source = relationship("SourceConfig", back_populates="captures")

    __table_args__ = (
        Index("ix_captures_source_captured", "source_id", "captured_at"),
        Index("ix_captures_sha256", "sha256"),
    )


class ContentItem(Base):
    """东西 —— 一条离散内容，只管「它是什么」（D13）"""

    __tablename__ = "content_items"

    id = Column(String, primary_key=True, default=_uuid)
    source_id = Column(
        String, ForeignKey("source_configs.id", ondelete="SET NULL"), nullable=True
    )
    capture_id = Column(
        String, ForeignKey("captures.id", ondelete="SET NULL"), nullable=True
    )
    kind = Column(
        String,
        nullable=False,
        default=ContentKind.POST.value,
        server_default=ContentKind.POST.value,
    )
    title = Column(String, nullable=False)
    external_id = Column(String, nullable=False)
    url = Column(String, nullable=True)
    author = Column(String, nullable=True)

    raw_data = Column(JSONB, nullable=True)
    body = Column(Text, nullable=True)
    analysis_result = Column(JSONB, nullable=True)
    pipeline_status = Column(
        String,
        nullable=False,
        default=PipelineItemStatus.READY.value,
        server_default=PipelineItemStatus.READY.value,
    )

    published_at = Column(DateTime, nullable=True)
    collected_at = Column(DateTime, default=utcnow)
    title_hash = Column(BigInteger, nullable=True)

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    # Relationships
    source = relationship("SourceConfig", back_populates="content_items")
    capture = relationship("Capture")
    assets = relationship(
        "Asset", back_populates="content", cascade="all, delete-orphan"
    )
    state = relationship(
        "ItemState", back_populates="content", uselist=False, cascade="all, delete-orphan"
    )
    events = relationship(
        "ItemEvent", back_populates="content", cascade="all, delete-orphan"
    )
    outgoing_links = relationship(
        "ItemLink",
        foreign_keys="ItemLink.from_id",
        back_populates="from_item",
        cascade="all, delete-orphan",
    )
    incoming_links = relationship(
        "ItemLink",
        foreign_keys="ItemLink.to_id",
        back_populates="to_item",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint("source_id", "external_id", name="uq_source_external"),
        Index(
            "uq_content_film_external",
            "external_id",
            unique=True,
            postgresql_where=sql_text("kind = 'film'"),
        ),
        Index("ix_content_kind", "kind"),
        Index("ix_content_source_id", "source_id"),
        Index("ix_content_capture_id", "capture_id"),
        Index("ix_content_pipeline_status", "pipeline_status"),
        Index("ix_content_url", "url"),
        Index("ix_content_collected_at", "collected_at"),
        Index("ix_content_published_at", "published_at"),
        Index("ix_content_title_hash", "title_hash"),
        Index(
            "ix_content_source_status_collected",
            "source_id",
            "pipeline_status",
            "collected_at",
        ),
        Index(
            "ix_content_title_trgm",
            "title",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        ),
        Index(
            "ix_content_body_trgm",
            "body",
            postgresql_using="gin",
            postgresql_ops={"body": "gin_trgm_ops"},
        ),
        Index(
            "ix_content_author_trgm",
            "author",
            postgresql_using="gin",
            postgresql_ops={"author": "gin_trgm_ops"},
        ),
        Index(
            "ix_content_url_trgm",
            "url",
            postgresql_using="gin",
            postgresql_ops={"url": "gin_trgm_ops"},
        ),
    )


# 通用信息流口径：完全从 kinds.py 的 in_feed 策略字段生成（不再硬编码排除名单）
FEED_SCOPE = ContentItem.kind.in_(in_feed_kinds())


class Asset(Base):
    """资源 —— 从属于东西的文件载体，落没落地是状态（referenced -> landed，D34）"""

    __tablename__ = "assets"

    id = Column(String, primary_key=True, default=_uuid)
    content_id = Column(
        String, ForeignKey("content_items.id", ondelete="CASCADE"), nullable=False
    )
    role = Column(String, nullable=False)  # cover / poster / inline / enclosure / file
    source_url = Column(String, nullable=True)
    filename = Column(String, nullable=True)
    mime = Column(String, nullable=True)
    size = Column(BigInteger, nullable=True)
    state = Column(
        String, nullable=False, default="referenced", server_default="referenced"
    )  # referenced / landed
    sha256 = Column(String(64), nullable=True)
    data = Column(LargeBinary, nullable=True)  # landed 且 <5MB（STORAGE EXTERNAL）
    path = Column(String, nullable=True)       # landed 且 >=5MB（data/blobs/<sha256> 键）
    meta = Column(JSONB, nullable=True)

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    content = relationship("ContentItem", back_populates="assets")

    __table_args__ = (
        Index("ix_assets_content_id", "content_id"),
        Index("ix_assets_content_role", "content_id", "role"),
        Index("ix_assets_sha256", "sha256"),
        Index("ix_assets_state", "state"),
    )


# 图片/小附件本身已压缩，跳过 PostgreSQL TOAST 压缩（DM §3.2）
event.listen(
    Asset.__table__,
    "after_create",
    DDL("ALTER TABLE assets ALTER COLUMN data SET STORAGE EXTERNAL").execute_if(
        dialect="postgresql"
    ),
)


class ItemState(Base):
    """状态 —— 每东西至多一行：表态字段为事件投影，观测字段为最新观测值（D14、D34）"""

    __tablename__ = "item_states"

    content_id = Column(
        String, ForeignKey("content_items.id", ondelete="CASCADE"), primary_key=True
    )

    # 表态字段（全部由 item_events 投影生成，可全量重建）
    status = Column(String, nullable=True)
    rating = Column(SmallInteger, nullable=True)
    favorited_at = Column(DateTime, nullable=True)
    lead_at = Column(DateTime, nullable=True)
    note = Column(Text, nullable=True)
    tags = Column(ARRAY(String), nullable=False, default=list, server_default="{}")
    marked_at = Column(DateTime, nullable=True)

    # 观测字段（高频更新，直接记录最新值）
    progress = Column(Float, nullable=True)
    extra = Column(JSONB, nullable=True)

    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    content = relationship("ContentItem", back_populates="state")

    __table_args__ = (
        Index("ix_item_states_status", "status"),
        Index("ix_item_states_favorited_at", "favorited_at"),
        Index("ix_item_states_lead_at", "lead_at"),
        Index(
            "ix_item_states_note_trgm",
            "note",
            postgresql_using="gin",
            postgresql_ops={"note": "gin_trgm_ops"},
        ),
    )


class ItemEvent(Base):
    """事件 —— 发生在东西上的事，只追加，唯一真相（D14、D34）"""

    __tablename__ = "item_events"

    id = Column(String, primary_key=True, default=_uuid)
    content_id = Column(
        String, ForeignKey("content_items.id", ondelete="CASCADE"), nullable=False
    )
    type = Column(String, nullable=False)
    at = Column(DateTime, nullable=True)
    precision = Column(String, nullable=True)
    text = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
    location = Column(String, nullable=True)
    external_id = Column(String, nullable=True)
    origin = Column(String, nullable=False)
    capture_id = Column(
        String, ForeignKey("captures.id", ondelete="SET NULL"), nullable=True
    )
    target_id = Column(
        String, ForeignKey("item_events.id", ondelete="CASCADE"), nullable=True
    )
    meta = Column(JSONB, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    content = relationship("ContentItem", back_populates="events")
    capture = relationship("Capture")
    target = relationship("ItemEvent", remote_side="ItemEvent.id")

    __table_args__ = (
        Index("ix_item_events_content_created", "content_id", "created_at"),
        Index("ix_item_events_content_type", "content_id", "type"),
        Index("ix_item_events_at", "at"),
        Index("ix_item_events_created_at", "created_at"),
        Index("ix_item_events_target_id", "target_id"),
        Index("ix_item_events_capture_id", "capture_id"),
        Index(
            "uq_item_events_sync_ext",
            "content_id",
            "origin",
            "external_id",
            unique=True,
            postgresql_where=sql_text("external_id IS NOT NULL"),
        ),
        Index(
            "ix_item_events_text_trgm",
            "text",
            postgresql_using="gin",
            postgresql_ops={"text": "gin_trgm_ops"},
        ),
        Index(
            "ix_item_events_note_trgm",
            "note",
            postgresql_using="gin",
            postgresql_ops={"note": "gin_trgm_ops"},
        ),
    )


class ItemLink(Base):
    """关系 —— 东西之间的有向关系（首批 derived_from / duplicate_of，D13、D20）"""

    __tablename__ = "item_links"

    from_id = Column(
        String, ForeignKey("content_items.id", ondelete="CASCADE"), primary_key=True
    )
    to_id = Column(
        String, ForeignKey("content_items.id", ondelete="CASCADE"), primary_key=True
    )
    rel = Column(String, primary_key=True)
    origin = Column(String, nullable=False, default="system")
    created_at = Column(DateTime, nullable=False, default=utcnow)
    meta = Column(JSONB, nullable=True)

    from_item = relationship(
        "ContentItem", foreign_keys=[from_id], back_populates="outgoing_links"
    )
    to_item = relationship(
        "ContentItem", foreign_keys=[to_id], back_populates="incoming_links"
    )

    __table_args__ = (
        Index("ix_item_links_to_rel", "to_id", "rel"),
        Index("ix_item_links_from_rel", "from_id", "rel"),
    )


class DataPoint(Base):
    """时序点 —— 发生在没有主语的序列上的数值（D19）"""

    __tablename__ = "data_points"

    id = Column(String, primary_key=True, default=_uuid)
    series = Column(String, nullable=False)
    source_id = Column(
        String, ForeignKey("source_configs.id", ondelete="CASCADE"), nullable=True
    )
    ts = Column(DateTime, nullable=False)
    value = Column(Float, nullable=True)
    meta = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=utcnow)

    source = relationship("SourceConfig", back_populates="data_points")

    __table_args__ = (
        UniqueConstraint("series", "ts", name="uq_data_points_series_ts"),
        Index("ix_data_points_source_ts", "source_id", "ts"),
        Index("ix_data_points_ts", "ts"),
    )


class CollectionRecord(Base):
    """数据源抓取运行记录（运维表，供智能调度算法与健康度统计使用）"""

    __tablename__ = "collection_records"

    id = Column(String, primary_key=True, default=_uuid)
    source_id = Column(
        String, ForeignKey("source_configs.id", ondelete="CASCADE"), nullable=False
    )
    status = Column(String, default="running")
    items_found = Column(Integer, default=0)
    items_new = Column(Integer, default=0)
    error_message = Column(Text)
    started_at = Column(DateTime, default=utcnow)
    completed_at = Column(DateTime, nullable=True)

    source = relationship("SourceConfig", back_populates="collection_records")

    __table_args__ = (
        Index("ix_colrec_source_id", "source_id"),
        Index("ix_colrec_source_started", "source_id", "started_at"),
        Index("ix_colrec_source_status_started", "source_id", "status", "started_at"),
    )

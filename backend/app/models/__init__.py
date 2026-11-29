"""ORM 模型汇总 — 确保所有模型在 mapper 配置前完成注册"""

from app.models.credential import PlatformCredential  # noqa: F401
from app.models.content import (  # noqa: F401
    Asset,
    Capture,
    CollectionRecord,
    ContentItem,
    DataPoint,
    ItemEvent,
    ItemLink,
    ItemState,
    SourceConfig,
)
from app.models.pipeline import PipelineExecution, PipelineStep, PipelineTemplate  # noqa: F401
from app.models.prompt_template import PromptTemplate  # noqa: F401
from app.models.sync_progress import SyncTaskProgress  # noqa: F401
from app.models.system_setting import SystemSetting  # noqa: F401

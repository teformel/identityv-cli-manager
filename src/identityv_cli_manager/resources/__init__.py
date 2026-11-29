"""
资源管理包

对外暴露资源管理器及其下载 / 校验 / 补丁组件、索引传输层与数据模型。
"""

from .downloader import Downloader, DownloadError
from .manager import ResourceManager
from .models import (
    DownloadResult,
    DownloadTask,
    ManifestTransport,
    PatchPlan,
    PatchResult,
    ProgressCallback,
    ResourceCheckResult,
    ResourceFile,
    ResourceManifest,
    ResourceServer,
    ResourceUpdateResult,
)
from .patcher import Patcher
from .predownload import PredownloadManager
from .tiers import (
    TIER_NAMES,
    TIER_ORDER,
    ResourceTierManager,
    TierStatus,
    normalize_tier,
)
from .transports import HttpIndexTransport, LocalIndexTransport
from .validator import Validator

__all__ = [
    "DownloadError",
    "DownloadResult",
    "DownloadTask",
    "Downloader",
    "HttpIndexTransport",
    "LocalIndexTransport",
    "ManifestTransport",
    "PatchPlan",
    "PatchResult",
    "Patcher",
    "PredownloadManager",
    "ProgressCallback",
    "ResourceCheckResult",
    "ResourceFile",
    "ResourceManager",
    "ResourceManifest",
    "ResourceServer",
    "ResourceTierManager",
    "ResourceUpdateResult",
    "TIER_NAMES",
    "TIER_ORDER",
    "TierStatus",
    "Validator",
    "normalize_tier",
]

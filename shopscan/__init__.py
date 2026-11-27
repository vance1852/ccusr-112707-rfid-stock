"""门店盘点与自提履约领域包（Python 3.11 标准库实现）。"""
from .config import SiteConfig
from .errors import PickupMismatch, ProtocolError, StoreOperationError
from .evidence import EvidenceEngine, LocationTimeline, grade_read
from .fulfillment import OrderBook
from .ingest import ParsedFeed, parse_frames
from .service import StoreService
from .types import (
    Bucket,
    Coverage,
    Grade,
    HandoffKind,
    OrderState,
    OrderView,
    RescanSegment,
    ZoneCount,
)

__all__ = [
    "SiteConfig",
    "StoreService",
    "EvidenceEngine",
    "LocationTimeline",
    "OrderBook",
    "ParsedFeed",
    "parse_frames",
    "grade_read",
    "ProtocolError",
    "StoreOperationError",
    "PickupMismatch",
    "Bucket",
    "Coverage",
    "Grade",
    "HandoffKind",
    "OrderState",
    "OrderView",
    "RescanSegment",
    "ZoneCount",
]

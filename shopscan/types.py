"""领域模型：盘点证据、区位口径与自提履约状态。

所有对象都是可序列化的值对象，判定依据（读数、凭证、帧号）通过
``refs`` 一路带到柜台查询结果，保证事后能解释“当时为什么这样判”。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Coverage(str, Enum):
    """天线/区位的覆盖口径。"""

    NONE = "none"        # 从未申报覆盖
    PARTIAL = "partial"  # 只覆盖了部分测段，缺位不能视为空位
    COMPLETE = "complete"  # 测段完整覆盖，缺位才有资格提缺失


class Grade(str, Enum):
    """单条标签读数的可信分级。"""

    CONFIRMING = "confirming"    # 区内可信读数：本区天线、信号可靠
    CROSS_READ = "cross_read"    # 可能串读：长距天线读到相邻区的货
    UNVERIFIED = "unverified"    # 未证实扫到：信号或归属不足以采信


class Bucket(str, Enum):
    """区位盘点对一件货给出的最终归类。"""

    CONFIRMED = "confirmed"                    # 区内已确认
    POSSIBLE_CROSS = "possible_cross"          # 可能串读
    UNVERIFIED_SCAN = "unverified_scan"        # 未证实扫到
    MISSING = "missing"                        # 覆盖可信时才可提出的缺失
    UNKNOWN_UNCOVERED = "unknown_uncovered"    # 覆盖不足，缺位无意义
    TRANSFERRED_OUT = "transferred_out"        # 有凭证移出，已在他处入账
    PICKED_UP = "picked_up"                    # 已被顾客取走


class OrderState(str, Enum):
    """自提订单状态。"""

    PENDING_VERIFICATION = "pending_verification"  # 缺证又无替代，保留待核
    LOCKED = "locked"                              # 已绑定门店实物
    SUBSTITUTING = "substituting"                  # 替代切换进行中（双向保护）
    PICKED_UP = "picked_up"                        # 柜台确认取走，终态
    REJECTED = "rejected"                          # 请求本身不合法


class HandoffKind(str, Enum):
    """实物移交凭证类型。"""

    MOVE = "move"            # 店员跨区移交
    RELOCATE = "relocate"    # 后台调整区位
    PICKUP = "pickup"        # 柜台交给顾客


@dataclass
class ReadObservation:
    """去重后的一次标签读数（同一读数重发只保留一条）。"""

    sid: str
    antenna: str
    tag: str
    dbm: int
    captured_at: int
    first_received: int
    frame_refs: list[int] = field(default_factory=list)
    backfilled: bool = False
    grade: Grade | None = None


@dataclass
class CoverageDeclaration:
    """盘点员对某会话下某根天线的覆盖申报。"""

    sid: str
    antenna: str
    coverage: Coverage
    captured_at: int
    frame_refs: list[int] = field(default_factory=list)


@dataclass
class Session:
    """一次按区申报的盘点会话（扫描口径）。"""

    sid: str
    zone: str
    started_at: int
    start_frame: int
    ended_at: int | None = None
    end_frame: int | None = None

    @property
    def closed(self) -> bool:
        return self.ended_at is not None

    def covers(self, captured_at: int) -> bool:
        """读数的现场时刻是否落在本会话的扫描时间范围内。"""
        if captured_at < self.started_at:
            return False
        return self.ended_at is None or captured_at <= self.ended_at


@dataclass
class Handoff:
    """带凭证的实物移交；只有凭证能权威改变货的区位。"""

    kind: HandoffKind
    tag: str
    at: int
    frame_ref: int
    from_zone: str | None = None
    to_zone: str | None = None
    voucher: str | None = None


@dataclass
class Notice:
    """接入层拒收/存疑记录，不静默丢消息。"""

    frame_ref: int
    code: str
    detail: str


@dataclass
class TagEvidence:
    """一件货在某个区位的盘点结论与依据。"""

    tag: str
    bucket: Bucket
    refs: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class RescanSegment:
    """需要补扫的天线测段。"""

    zone: str
    antenna: str
    coverage: Coverage
    sid: str | None
    detail: str


@dataclass
class ZoneCount:
    """一个区位的完整盘点口径。"""

    zone: str
    fully_covered: bool
    buckets: dict[Bucket, list[TagEvidence]]
    rescan: list[RescanSegment]


@dataclass
class HistoryEntry:
    """订单判定轨迹上的一步，带证据引用。"""

    at: int
    kind: str
    detail: str
    refs: list[str] = field(default_factory=list)


@dataclass
class OrderView:
    """柜台查询订单时看到的完整视图。"""

    order_id: str
    sku: str
    target_zone: str
    state: OrderState
    bound_tag: str | None
    substitute_tag: str | None
    deliverable: bool
    impact: str | None
    history: list[HistoryEntry]

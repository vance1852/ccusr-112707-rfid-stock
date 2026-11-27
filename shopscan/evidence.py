"""盘点证据引擎：读数分级、位置时间线、四类库存桶与补扫建议。

核心纪律：

* 一条读数只有落在所属会话的扫描时间范围内才有效；读取器补帧按现场
  时刻（``captured``）归位，而不是按接收顺序。
* 同一标签被多根天线看到时，按读数逐条分级，区位汇总结论取最强证据。
* RFID 读数不能移动货物——只有带凭证的移交能权威改变区位；没有可靠
  交接时，到达时间再接近也不允许直接跳区。
* 一处区域没有读到某件货，只有在该区域完整覆盖、且该件货没有凭证指向
  他处时，才能提出真正的缺失，否则只是“未覆盖”。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import SiteConfig
from .ingest import ParsedFeed
from .types import (
    Bucket,
    Coverage,
    Grade,
    Handoff,
    HandoffKind,
    ReadObservation,
    RescanSegment,
    Session,
    TagEvidence,
    ZoneCount,
)

# 信号强度阈值（dBm，含阈值本身）：弱于该值的读数不能作为确认证据
STRONG_DBM = -60
# 长距天线对本区信号的确认阈值（更容易读到邻区，门槛更高）
LONG_RANGE_STRONG_DBM = -55

_BUCKET_RANK = {
    Bucket.CONFIRMED: 3,
    Bucket.POSSIBLE_CROSS: 2,
    Bucket.UNVERIFIED_SCAN: 1,
}


@dataclass
class LocationTimeline:
    """一件货的位置时间线：凭证事件权威，读数只作证据。"""

    tag: str
    initial_zone: str
    events: list[Handoff] = field(default_factory=list)

    def zone_at(self, when: int) -> str:
        zone = self.initial_zone
        for event in self.events:
            if event.at <= when and event.to_zone is not None:
                zone = event.to_zone
        return zone

    @property
    def latest(self) -> Handoff | None:
        return self.events[-1] if self.events else None

    @property
    def picked_up(self) -> bool:
        return bool(self.events) and self.events[-1].kind == HandoffKind.PICKUP

    def pickup_zone(self) -> str | None:
        for event in self.events:
            if event.kind is HandoffKind.PICKUP:
                return event.from_zone or self.initial_zone
        return None


def grade_read(
    obs: ReadObservation,
    session: Session,
    config: SiteConfig,
    tag_zone_at_read: str | None = None,
) -> Grade:
    """按天线归属、读取器口径、信号强度和标签当时的权威区位分级。"""
    read_zone = config.zone_of_antenna(obs.antenna)
    if not session.covers(obs.captured_at):
        # 会话口径之外（含补帧落在开始前/结束后）：未证实扫到
        return Grade.UNVERIFIED

    # 标签权威区位与扫描区位不同：本区天线读到的是“别人区里的货”，
    # 长距弱信号即相邻货架串读；其余情况证据不足，存疑处理
    if tag_zone_at_read is not None and tag_zone_at_read != session.zone:
        if config.is_long_range(obs.antenna) and obs.dbm < STRONG_DBM:
            return Grade.CROSS_READ
        return Grade.UNVERIFIED

    if read_zone == session.zone:
        threshold = LONG_RANGE_STRONG_DBM if config.is_long_range(obs.antenna) else STRONG_DBM
        return Grade.CONFIRMING if obs.dbm >= threshold else Grade.UNVERIFIED
    return Grade.UNVERIFIED


def _read_ref(obs: ReadObservation) -> str:
    return f"read#{obs.antenna}:{obs.tag}@t{obs.captured_at}[frames{obs.frame_refs}]"


def _handoff_ref(event: Handoff) -> str:
    return f"{event.kind.value}#{event.tag}@t{event.at}/frame{event.frame_ref}/{event.voucher or ''}"


class EvidenceEngine:
    """基于接入后的 ParsedFeed 提供全部盘点判定；可随补帧增量刷新。"""

    def __init__(self, feed: ParsedFeed, config: SiteConfig):
        self.feed = feed
        self.config = config
        self.timelines: dict[str, LocationTimeline] = {}
        for tag, zone in config.stock.items():
            self.timelines[tag] = LocationTimeline(tag, zone)
        self.refresh()

    def refresh(self) -> None:
        """新帧/补帧到达后重建时间线并重新分级，判定全部可复算。"""
        for timeline in self.timelines.values():
            timeline.events.clear()
        for event in sorted(self.feed.handoffs, key=lambda h: (h.at, h.frame_ref)):
            timeline = self.timelines.get(event.tag)
            if timeline is None:
                continue
            if event.kind is HandoffKind.PICKUP and event.from_zone is None:
                # 接入层只知道标签，取走起区按该时刻之前的权威区位推导
                event.from_zone = timeline.zone_at(event.at)
            timeline.events.append(event)
        for obs in self.feed.reads:
            session = self.feed.sessions[obs.sid]
            tag_zone = self.timelines[obs.tag].zone_at(obs.captured_at)
            obs.grade = grade_read(obs, session, self.config, tag_zone)

    # ---- 基础查询 --------------------------------------------------------
    def reads_for(self, tag: str) -> list[ReadObservation]:
        return sorted(
            (r for r in self.feed.reads if r.tag == tag),
            key=lambda r: (r.captured_at, r.first_received),
        )

    def confirming_reads(
        self, tag: str, zone: str, arrival_cutoff: int | None = None
    ) -> list[ReadObservation]:
        """该货在目标区的全部确认级读数（按现场时刻）。

        ``arrival_cutoff`` 给定时，只计入该接收序号之前已经到达的证据，
        保证历史决策不会“提前看到”读取器后来补交的扫描。
        """
        out = []
        for obs in self.reads_for(tag):
            if arrival_cutoff is not None and obs.first_received > arrival_cutoff:
                continue
            session = self.feed.sessions[obs.sid]
            if (
                session.zone == zone
                and obs.grade is Grade.CONFIRMING
                and self.config.zone_of_antenna(obs.antenna) == zone
            ):
                out.append(obs)
        return out

    def horizon(self) -> int:
        """当前已知的最晚现场时刻，补帧到达后自然向后推。"""
        moments = [s.started_at for s in self.feed.sessions.values()]
        moments += [r.captured_at for r in self.feed.reads]
        moments += [h.at for h in self.feed.handoffs]
        moments += [e.captured_at for e in self.feed.link_events]
        return max(moments, default=0)

    # ---- 覆盖口径 --------------------------------------------------------
    def antenna_coverage(self, zone: str) -> dict[str, Coverage]:
        """每根天线的最终覆盖口径，取该天线最后一次申报。"""
        result: dict[str, Coverage] = {}
        for decl in self.feed.coverage:
            session = self.feed.sessions[decl.sid]
            if session.zone == zone:
                result[decl.antenna] = decl.coverage
        return result

    def zone_fully_covered(self, zone: str) -> bool:
        declared = self.antenna_coverage(zone)
        return all(
            declared.get(antenna) is Coverage.COMPLETE
            for antenna in self.config.antennas_of(zone)
        )

    def rescan_segments(self, zone: str) -> list[RescanSegment]:
        """覆盖申报中不完整/缺失的测段，换班后照此续扫原范围。"""
        segments: list[RescanSegment] = []
        declared = self.antenna_coverage(zone)
        owner_sid: dict[str, str] = {}
        for decl in self.feed.coverage:
            if self.feed.sessions[decl.sid].zone == zone:
                owner_sid[decl.antenna] = decl.sid
        for antenna in self.config.antennas_of(zone):
            coverage = declared.get(antenna, Coverage.NONE)
            if coverage is not Coverage.COMPLETE:
                if coverage is Coverage.NONE:
                    detail = "该天线没有任何覆盖申报，整段未扫"
                else:
                    detail = "仅申报 partial，存在未覆盖测段，缺位不可计为空位"
                segments.append(
                    RescanSegment(zone, antenna, coverage, owner_sid.get(antenna), detail)
                )
        return segments

    # ---- 区位盘点 --------------------------------------------------------
    def zone_count(self, zone: str) -> ZoneCount:
        # 查询前刷新，纳入处理过程中追加的取走等终态凭证
        self.refresh()
        buckets: dict[Bucket, list[TagEvidence]] = {b: [] for b in Bucket}
        fully_covered = self.zone_fully_covered(zone)

        for tag in sorted(self.config.items):
            evidence = self._tag_zone_evidence(tag, zone, fully_covered)
            if evidence is not None:
                buckets[evidence.bucket].append(evidence)

        return ZoneCount(zone, fully_covered, buckets, self.rescan_segments(zone))

    def _zone_roster(self, zone: str) -> set[str]:
        """与该区位有关的货：权威在区、本区扫到、凭证涉及、登记在册。"""
        roster = set()
        for tag, timeline in self.timelines.items():
            if timeline.zone_at(self.horizon()) == zone:
                roster.add(tag)
            if any(
                e.from_zone == zone or e.to_zone == zone for e in timeline.events
            ):
                roster.add(tag)
            # 取走没有目的区，按取走发生的区位保留在花名册中
            if timeline.picked_up and timeline.pickup_zone() == zone:
                roster.add(tag)
            if self.config.stock.get(tag) == zone:
                roster.add(tag)
        for obs in self.feed.reads:
            if self.feed.sessions[obs.sid].zone == zone:
                roster.add(obs.tag)
        return roster

    def _tag_zone_evidence(
        self, tag: str, zone: str, fully_covered: bool
    ) -> TagEvidence | None:
        timeline = self.timelines[tag]
        if tag not in self._zone_roster(zone):
            return None

        # 1) 已取走：只在取走发生的区位入账，终态出局，旧缺货处理不能再释放
        if timeline.picked_up:
            if timeline.pickup_zone() != zone:
                return None
            return TagEvidence(
                tag,
                Bucket.PICKED_UP,
                [_handoff_ref(timeline.latest)],
                "柜台已确认取走",
            )

        current_zone = timeline.zone_at(self.horizon())
        zone_reads = [
            r for r in self.reads_for(tag)
            if self.feed.sessions[r.sid].zone == zone
        ]

        # 2) 凭证权威指向他处：本区读数不再计为在架货，避免一份货算两次。
        #    注意：权威区位不同但没有任何涉及本区的凭证时，不能算“移出”——
        #    那只是邻区货被串读到，交给下面的读数分级桶处理。
        if current_zone != zone:
            involving = [
                e for e in timeline.events
                if e.kind in (HandoffKind.MOVE, HandoffKind.RELOCATE)
                and zone in (e.from_zone, e.to_zone)
            ]
            if involving:
                return TagEvidence(
                    tag,
                    Bucket.TRANSFERRED_OUT,
                    [_handoff_ref(e) for e in involving],
                    f"凭证显示现位于 {current_zone}，本区读数不再计为在架货",
                )

        # 3) 凭证确认调入：权威在架，即使尚未被本区天线读到也算确认
        moved_in = any(
            e.kind in (HandoffKind.MOVE, HandoffKind.RELOCATE) and e.to_zone == zone
            for e in timeline.events
        )

        # 4) 本区有读数：按最强证据汇总
        if zone_reads:
            best = max(zone_reads, key=lambda r: _BUCKET_RANK.get(
                _bucket_for_grade(r.grade), 0
            ))
            bucket = _bucket_for_grade(best.grade)
            refs = [_read_ref(r) for r in zone_reads]
            if moved_in and bucket is not Bucket.CONFIRMED:
                bucket = Bucket.CONFIRMED
                refs += [
                    _handoff_ref(e)
                    for e in timeline.events
                    if e.to_zone == zone
                ]
            note = {
                Bucket.CONFIRMED: "区内可信读数/移交凭证确认在架",
                Bucket.POSSIBLE_CROSS: "仅长距弱信号读到，按可能串读处理",
                Bucket.UNVERIFIED_SCAN: "读数落在会话口径外或信号不足，未证实",
            }[bucket]
            return TagEvidence(tag, bucket, refs, note)

        if moved_in:
            return TagEvidence(
                tag,
                Bucket.CONFIRMED,
                [
                    _handoff_ref(e)
                    for e in timeline.events if e.to_zone == zone
                ],
                "移交凭证确认在架，等待本区 RFID 复核读数",
            )

        # 5) 无读数、无调入凭证：覆盖可信才可以提缺失，否则只是未覆盖
        if fully_covered:
            refs = [
                f"coverage#{zone} 全部天线 complete",
                f"stock#{tag} 登记区位 {self.config.stock[tag]}",
            ]
            return TagEvidence(tag, Bucket.MISSING, refs, "完整覆盖下未读到，提出缺失")
        return TagEvidence(
            tag,
            Bucket.UNKNOWN_UNCOVERED,
            [f"coverage#{zone} 存在 partial/未申报测段"],
            "覆盖不足，未读到不等于空位，需补扫后再判",
        )

    # ---- 会话收束 --------------------------------------------------------
    def session_window(self, sid: str) -> tuple[int, int]:
        session = self.feed.sessions[sid]
        return session.started_at, session.ended_at if session.ended_at else self.horizon()


def _bucket_for_grade(grade: Grade) -> Bucket:
    if grade is Grade.CONFIRMING:
        return Bucket.CONFIRMED
    if grade is Grade.CROSS_READ:
        return Bucket.POSSIBLE_CROSS
    return Bucket.UNVERIFIED_SCAN

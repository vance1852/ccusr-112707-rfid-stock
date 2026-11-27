"""帧接入：按接收顺序解码现场消息，处理补帧、重发去重和扫描口径。

设备重连后补交的旧扫描仍携带原 ``captured`` 现场时刻；是否属于补帧以
``received > captured`` 判定。同一根天线对同一标签在同一现场时刻的重复
报送只保留一条读数，帧号全部保留以便追溯。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import SiteConfig
from .errors import ProtocolError
from .types import (
    Coverage,
    CoverageDeclaration,
    Handoff,
    HandoffKind,
    Notice,
    ReadObservation,
    Session,
)


@dataclass
class LockRequest:
    order_id: str
    sku: str
    target_zone: str
    captured_at: int
    frame_ref: int


@dataclass
class PickupRequest:
    order_id: str
    tag: str
    captured_at: int
    frame_ref: int


@dataclass
class LinkEvent:
    online: bool
    captured_at: int
    frame_ref: int


@dataclass
class ParsedFeed:
    sessions: dict[str, Session] = field(default_factory=dict)
    reads: list[ReadObservation] = field(default_factory=list)
    coverage: list[CoverageDeclaration] = field(default_factory=list)
    handoffs: list[Handoff] = field(default_factory=list)
    lock_requests: list[LockRequest] = field(default_factory=list)
    pickup_requests: list[PickupRequest] = field(default_factory=list)
    link_events: list[LinkEvent] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)

    def reads_of(self, sid: str) -> list[ReadObservation]:
        return [r for r in self.reads if r.sid == sid]

    def coverage_of(self, sid: str) -> list[CoverageDeclaration]:
        return [c for c in self.coverage if c.sid == sid]

    def reader_online_at(self, captured_at: int) -> bool | None:
        """最近一次链路申报；没有任何申报时返回 None。"""
        online = None
        for event in self.link_events:
            if event.captured_at <= captured_at:
                online = event.online
            else:
                break
        return online


def _coverage_value(raw: str) -> Coverage:
    try:
        return Coverage(raw)
    except ValueError as exc:  # pragma: no cover - 由协议测试覆盖
        raise ProtocolError(f"未知覆盖口径: {raw}") from exc


def parse_frames(frames: list[dict], config: SiteConfig) -> ParsedFeed:
    """按接收顺序解析全部帧；问题帧进 ``notices``，不打断其余消息。"""
    feed = ParsedFeed()
    # (会话, 天线, 货签, 现场时刻) -> 已保留的读数
    read_index: dict[tuple[str, str, str, int], ReadObservation] = {}

    for frame in frames:
        arrival = frame["arrival"]
        try:
            config.check_frame(frame)
        except ProtocolError as exc:
            feed.notices.append(Notice(arrival, "bad_frame", str(exc)))
            continue

        kind = frame["type"]
        args = frame["args"]
        captured = frame["captured"]
        received = frame["received"]

        if kind == "scan_start":
            sid, zone = args
            if sid in feed.sessions:
                feed.notices.append(Notice(arrival, "duplicate_scan_start", sid))
                continue
            if zone not in config.zones:
                feed.notices.append(Notice(arrival, "unknown_zone", zone))
                continue
            feed.sessions[sid] = Session(sid, zone, captured, arrival)

        elif kind == "scan_end":
            (sid,) = args
            session = feed.sessions.get(sid)
            if session is None:
                feed.notices.append(Notice(arrival, "unknown_session", sid))
            elif session.closed:
                feed.notices.append(Notice(arrival, "duplicate_scan_end", sid))
            else:
                session.ended_at = captured
                session.end_frame = arrival

        elif kind == "coverage":
            sid, antenna, raw_coverage = args
            session = feed.sessions.get(sid)
            if session is None:
                feed.notices.append(Notice(arrival, "unknown_session", sid))
                continue
            if antenna not in config.antennas_of(session.zone):
                feed.notices.append(Notice(arrival, "antenna_not_in_zone", f"{sid}:{antenna}"))
                continue
            feed.coverage.append(
                CoverageDeclaration(
                    sid, antenna, _coverage_value(raw_coverage), captured, [arrival]
                )
            )

        elif kind == "read":
            sid, antenna, tag, dbm = args
            session = feed.sessions.get(sid)
            if session is None:
                feed.notices.append(Notice(arrival, "unknown_session", sid))
                continue
            try:
                config.zone_of_antenna(antenna)
                config.sku_of(tag)
            except ProtocolError as exc:
                feed.notices.append(Notice(arrival, "bad_read", str(exc)))
                continue
            key = (sid, antenna, tag, captured)
            existing = read_index.get(key)
            if existing is not None:
                # 读取器重发：证据合并，不产生第二份货
                existing.frame_refs.append(arrival)
                continue
            obs = ReadObservation(
                sid=sid,
                antenna=antenna,
                tag=tag,
                dbm=int(dbm),
                captured_at=captured,
                first_received=received,
                frame_refs=[arrival],
                backfilled=received > captured,
            )
            read_index[key] = obs
            feed.reads.append(obs)

        elif kind == "move":
            tag, from_zone, to_zone, voucher = args
            if tag not in config.items:
                feed.notices.append(Notice(arrival, "unknown_tag", tag))
                continue
            feed.handoffs.append(
                Handoff(
                    kind=HandoffKind.MOVE,
                    tag=tag,
                    at=captured,
                    frame_ref=arrival,
                    from_zone=from_zone,
                    to_zone=to_zone,
                    voucher=voucher,
                )
            )

        elif kind == "relocate":
            tag, zone, voucher = args
            if tag not in config.items:
                feed.notices.append(Notice(arrival, "unknown_tag", tag))
                continue
            feed.handoffs.append(
                Handoff(
                    kind=HandoffKind.RELOCATE,
                    tag=tag,
                    at=captured,
                    frame_ref=arrival,
                    # relocate 线协议只带目的区，起区取登记区位，保证区位筛选不漏
                    from_zone=config.stock.get(tag),
                    to_zone=zone,
                    voucher=voucher,
                )
            )

        elif kind == "lock":
            order_id, sku, target_zone = args
            if sku not in set(config.items.values()):
                feed.notices.append(Notice(arrival, "unknown_sku", sku))
                continue
            if target_zone not in config.zones:
                feed.notices.append(Notice(arrival, "unknown_zone", target_zone))
                continue
            feed.lock_requests.append(
                LockRequest(order_id, sku, target_zone, captured, arrival)
            )

        elif kind == "pickup":
            order_id, tag = args
            if tag not in config.items:
                feed.notices.append(Notice(arrival, "unknown_tag", tag))
                continue
            feed.pickup_requests.append(
                PickupRequest(order_id, tag, captured, arrival)
            )
            # 取走同时是位置时间线上的终态凭证；起区由证据引擎按时间线推导
            feed.handoffs.append(
                Handoff(
                    kind=HandoffKind.PICKUP,
                    tag=tag,
                    at=captured,
                    frame_ref=arrival,
                    voucher=f"pickup:{order_id}",
                )
            )

        elif kind == "link":
            (state,) = args
            if state not in ("online", "offline"):
                feed.notices.append(Notice(arrival, "bad_link_state", state))
                continue
            feed.link_events.append(LinkEvent(state == "online", captured, arrival))

        else:  # pragma: no cover - check_frame 已挡下未登记类型
            feed.notices.append(Notice(arrival, "unknown_type", kind))

    return feed

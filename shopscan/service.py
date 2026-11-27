"""门店盘点与自提履约门面。

事件按接收顺序串行应用，避免“后来的证据提前影响早先的决定”：

* 盘点证据（读数、覆盖、移交、链路）在接入层解码后，证据引擎按现场
  时刻（``captured``）归位——读取器重连补交的旧扫描也能落回正确时点。
* 每来一帧都基于“截至当前接收序号的帧前缀”重建证据并只对新帧做业务
  决策，因此第 N 帧的锁货/取走/替代永远看不到 N 之后才到达的证据；
  补帧带来的新证据只触发待核订单重估，不追溯改写历史。
* 所有对外方法共用同一把可重入锁，后台锁货与柜台取走并发时，同一件
  实物不可能同时配给两个订单。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

from .config import SiteConfig
from .evidence import EvidenceEngine
from .fulfillment import OrderBook
from .ingest import ParsedFeed, parse_frames
from .types import Notice, OrderView, ZoneCount


@dataclass
class IngestResult:
    accepted: int
    notices: list[Notice]


class StoreService:
    def __init__(self, config: SiteConfig):
        self.config = config
        self._lock = threading.RLock()
        self._frames: list[dict] = []
        self.feed = ParsedFeed()
        self.engine = EvidenceEngine(ParsedFeed(), config)
        self.orders = OrderBook(self.engine, config)

    # ======================================================================
    # 写入路径
    # ======================================================================
    def ingest_frame(self, frame: dict) -> IngestResult:
        with self._lock:
            return self._ingest([frame])

    def ingest_all(self, frames: list[dict]) -> IngestResult:
        with self._lock:
            return self._ingest(list(frames))

    def _ingest(self, frames: list[dict]) -> IngestResult:
        notices_before = len(self.feed.notices)
        self._frames.extend(frames)
        # 帧按接收序号连续追加；逐帧前缀重建，保证第 N 帧决策只见 <= N 的证据
        for frame in frames:
            prefix = self._frames[: frame["arrival"]]
            self.feed = parse_frames(prefix, self.config)
            self.engine.feed = self.feed
            self.engine.refresh()
            self._apply_business(frame)
            # 本帧带来的新证据可能让既有待核订单恢复锁定
            self.orders.reassess_pending(
                self.engine.horizon(),
                reason_ref=f"ingest/frame{frame['arrival']}",
            )
        return IngestResult(
            len(self._frames), list(self.feed.notices[notices_before:])
        )

    def _apply_business(self, frame: dict) -> None:
        kind = frame["type"]
        args = frame["args"]
        arrival = frame["arrival"]
        now = frame["captured"]

        if kind == "lock":
            order_id, sku, zone = args
            self.orders.lock(order_id, sku, zone, now, arrival)
        elif kind == "pickup":
            order_id, tag = args
            # 取走凭证已由接入层写入位置时间线，账本只做归属终态处理
            self.orders.pickup(order_id, tag, now, arrival)
        elif kind in ("move", "relocate"):
            if kind == "move":
                tag, _from, to_zone, _voucher = args
            else:
                tag, to_zone, _voucher = args
            self.orders.note_handoff_conflict(tag, to_zone, now, arrival)
        elif kind == "scan_end":
            (sid,) = args
            if sid in self.feed.sessions and self.feed.sessions[sid].closed:
                self.orders.note_session_closed(sid, now)

    # ======================================================================
    # 盘点查询路径
    # ======================================================================
    def zone_count(self, zone: str) -> ZoneCount:
        with self._lock:
            return self.engine.zone_count(zone)

    def all_zone_counts(self) -> list[ZoneCount]:
        with self._lock:
            return [self.engine.zone_count(zone) for zone in self.config.zones]

    def reader_online(self, captured_at: int) -> bool | None:
        with self._lock:
            return self.feed.reader_online_at(captured_at)

    # ======================================================================
    # 柜台查询路径（含判定溯源）
    # ======================================================================
    def query_order(self, order_id: str) -> OrderView:
        with self._lock:
            return self.orders.order_view(order_id)

    def reservation_of(self, tag: str) -> str | None:
        with self._lock:
            return self.orders.reservations.get(tag)

    def notices(self) -> list[Notice]:
        with self._lock:
            return list(self.feed.notices)

    # ======================================================================
    # 交互式场景入口（合成帧，同样走串行管线）
    # ======================================================================
    def request_lock(self, order_id: str, sku: str, zone: str, now: int) -> OrderView:
        with self._lock:
            self._synthetic(
                "pickup-desk", "lock", [order_id, sku, zone], now
            )
            return self.orders.order_view(order_id)

    def request_pickup(self, order_id: str, tag: str, now: int) -> OrderView:
        with self._lock:
            self._synthetic(
                "pickup-desk", "pickup", [order_id, tag], now
            )
            return self.orders.order_view(order_id)

    def _synthetic(self, source: str, msg_type: str, args: list, now: int) -> None:
        arrival = max((f["arrival"] for f in self._frames), default=0) + 1
        frame = {
            "arrival": arrival,
            "received": now,
            "captured": now,
            "source": source,
            "type": msg_type,
            "args": args,
        }
        self._ingest([frame])

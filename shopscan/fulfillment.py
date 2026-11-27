"""自提履约账本：锁货、取走、替代切换与待核保护。

不变量：

* 一件门店实物同一时刻最多属于一个订单（``reservations`` 反向表强制），
  柜台确认取走与后台给另一订单锁货串行经过同一张表，杜绝同物双配。
* 锁货必须落到具体货签；替代切换走两阶段，切换完成前原锁定件与替代件
  同时保留归属，任何第三单都拿不到。
* 证据明确指向锁定件已取走时，该件终态出局，旧缺货处理不能再次释放它。
* 缺证且无可信替代件的订单保留待核并写明影响，不向其他顾客做承诺。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import SiteConfig
from .errors import PickupMismatch, StoreOperationError
from .evidence import EvidenceEngine, _handoff_ref, _read_ref
from .types import (
    Bucket,
    HistoryEntry,
    HandoffKind,
    OrderState,
    OrderView,
)


@dataclass
class OrderRecord:
    order_id: str
    sku: str
    target_zone: str
    state: OrderState
    bound_tag: str | None
    substitute_tag: str | None = None
    impact: str | None = None
    history: list[HistoryEntry] = field(default_factory=list)
    protected_tags: set[str] = field(default_factory=set)
    """本单当前拥有归属的全部实物（锁定件 + 切换中的替代件）。"""

    def view(self, deliverable: bool) -> OrderView:
        return OrderView(
            order_id=self.order_id,
            sku=self.sku,
            target_zone=self.target_zone,
            state=self.state,
            bound_tag=self.bound_tag,
            substitute_tag=self.substitute_tag,
            deliverable=deliverable,
            impact=self.impact,
            history=list(self.history),
        )


class OrderBook:
    def __init__(self, engine: EvidenceEngine, config: SiteConfig):
        self.engine = engine
        self.config = config
        self.orders: dict[str, OrderRecord] = {}
        # tag -> order_id：当前拥有该实物归属的订单（含替代切换中的保护）
        self.reservations: dict[str, str] = {}

    # ======================================================================
    # 锁货
    # ======================================================================
    def lock(
        self,
        order_id: str,
        sku: str,
        target_zone: str,
        now: int,
        frame_ref: int,
    ) -> OrderView:
        if order_id in self.orders:
            raise StoreOperationError(f"订单 {order_id} 已存在，禁止重复锁货")
        record = OrderRecord(
            order_id=order_id,
            sku=sku,
            target_zone=target_zone,
            state=OrderState.LOCKED,
            bound_tag=None,
        )
        # 只依据本帧到达前已经收到的证据决策，补帧不能穿越时间影响历史判断
        tag, tier_note = self._pick_candidate(
            record, exclude=set(), cutoff=frame_ref
        )
        ref = f"lock/frame{frame_ref}@t{now}"
        if tag is None:
            record.state = OrderState.PENDING_VERIFICATION
            record.impact = (
                f"目标区 {target_zone} 没有可信且未被占用的 {sku} 实物；"
                "保留待核，待补扫或移交凭证落定后再判定，不向其他顾客承诺该库存"
            )
            record.history.append(
                HistoryEntry(now, "lock_pending", record.impact, [ref])
            )
            self.orders[order_id] = record
            return record.view(False)

        record.bound_tag = tag
        record.protected_tags.add(tag)
        self.reservations[tag] = order_id
        record.history.append(
            HistoryEntry(
                now,
                "locked",
                f"锁定实物 {tag}（{tier_note}），同物不得再配给其他订单",
                [ref, *self._tag_refs(tag, target_zone, frame_ref)],
            )
        )
        self.orders[order_id] = record
        return record.view(self._deliverable(record))

    def _pick_candidate(
        self,
        record: OrderRecord,
        exclude: set[str],
        cutoff: int | None = None,
    ) -> tuple[str | None, str]:
        """按证据可信度分层挑一件未被任何订单占用的实物。

        ``cutoff`` 为接收序号上限：分层只使用该时点之前已经到达的证据，
        保证读取器补帧不会追溯改写早先的锁货决定。
        """
        candidates = [
            tag
            for tag in self.config.tags_for_sku(record.sku)
            if tag not in self.reservations and tag not in exclude
            and not self.engine.timelines[tag].picked_up
            and not self._moved_out(tag, record.target_zone)
        ]
        tiers = [
            ("tier1", lambda t: self._tier1(t, record.target_zone, cutoff)),
            ("tier2", lambda t: self._tier2(t, record.target_zone)),
            ("tier3", lambda t: self._tier3(t, record.target_zone, cutoff)),
        ]
        for label, predicate in tiers:
            pool = sorted(tag for tag in candidates if predicate(tag))
            if pool:
                return pool[0], self._tier_note(label)
        return None, ""

    @staticmethod
    def _tier_note(label: str) -> str:
        return {
            "tier1": "目标区有确认级读数",
            "tier2": "登记在目标区且无移出凭证（盘点未收束时仍可履约）",
            "tier3": "有凭证新移入目标区，登记区位尚未更新",
        }[label]

    def _tier1(self, tag: str, zone: str, cutoff: int | None = None) -> bool:
        if self._moved_out(tag, zone):
            return False
        return bool(self.engine.confirming_reads(tag, zone, cutoff))

    def _tier2(self, tag: str, zone: str) -> bool:
        return (
            self.config.stock.get(tag) == zone
            and not self._moved_out(tag, zone)
            and not self.engine.timelines[tag].picked_up
        )

    def _tier3(self, tag: str, zone: str, cutoff: int | None = None) -> bool:
        timeline = self.engine.timelines[tag]
        moved_in = any(
            e.kind in (HandoffKind.MOVE, HandoffKind.RELOCATE)
            and e.to_zone == zone
            and (cutoff is None or e.frame_ref <= cutoff)
            for e in timeline.events
        )
        return moved_in and not self._moved_out(tag, zone)

    def _moved_out(self, tag: str, zone: str) -> bool:
        timeline = self.engine.timelines[tag]
        return timeline.zone_at(self.engine.horizon()) != zone and any(
            e.kind in (HandoffKind.MOVE, HandoffKind.RELOCATE)
            and (e.from_zone == zone or e.to_zone == zone)
            for e in timeline.events
        )

    # ======================================================================
    # 取走（不同柜台办理，只认锁定实物）
    # ======================================================================
    def pickup(
        self, order_id: str, tag: str, now: int, frame_ref: int
    ) -> OrderView:
        record = self._require(order_id)
        ref = f"pickup/frame{frame_ref}@t{now}"
        if record.state is OrderState.PICKED_UP:
            raise StoreOperationError(f"订单 {order_id} 已取走")
        if record.state is OrderState.PENDING_VERIFICATION:
            raise StoreOperationError(
                f"订单 {order_id} 仍待核，无锁定实物，柜台不能确认取走"
            )
        if tag not in record.protected_tags:
            owner = self.reservations.get(tag)
            raise PickupMismatch(
                f"取走件 {tag} 不属于订单 {order_id}"
                + (f"，当前归属订单 {owner}" if owner else "，该件未被本单锁定")
            )

        record.bound_tag = tag
        record.substitute_tag = None
        # 释放本单占用的其余实物（替代切换中原件可能还在保护集里）
        for other in list(record.protected_tags):
            if other != tag:
                self.reservations.pop(other, None)
        record.protected_tags = {tag}
        record.state = OrderState.PICKED_UP
        record.impact = None
        record.history.append(
            HistoryEntry(
                now,
                "picked_up",
                f"柜台确认实物 {tag} 取走，该件终态出局，任何缺货处理不得再次释放",
                [ref, _handoff_ref(self.engine.timelines[tag].events[-1])]
                if self.engine.timelines[tag].events else [ref],
            )
        )
        # 反向表保留终态归属，防止之后又被分配出去
        self.reservations[tag] = order_id
        return record.view(True)

    # ======================================================================
    # 盘点/凭证冲突与替代切换
    # ======================================================================
    def note_handoff_conflict(self, tag: str, to_zone: str, now: int, frame_ref: int):
        """凭证显示锁定件离开目标区，尝试可信替代。"""
        owner_id = self.reservations.get(tag)
        if owner_id is None:
            return
        record = self._require(owner_id)
        if record.state is OrderState.PICKED_UP:
            return
        ref = f"handoff/frame{frame_ref}@t{now}"
        timeline = self.engine.timelines[tag]
        record.history.append(
            HistoryEntry(
                now,
                "conflict_evidence",
                f"凭证显示锁定件 {tag} 被移交至 {to_zone}，目标区在架承诺受影响",
                [ref, *[_handoff_ref(e) for e in timeline.events if e.frame_ref == frame_ref]],
            )
        )
        self._substitute(record, now, ref, conflict_tag=tag)

    def note_session_closed(self, sid: str, now: int):
        """盘点会话收束：对目标区在本会话内的锁定件核对缺失证据。"""
        session = self.engine.feed.sessions[sid]
        count = self.engine.zone_count(session.zone)
        missing_tags = {e.tag for e in count.buckets[Bucket.MISSING]}
        for record in list(self.orders.values()):
            if record.state not in (OrderState.LOCKED, OrderState.SUBSTITUTING):
                continue
            if record.target_zone != session.zone:
                continue
            conflicted = {t for t in record.protected_tags if t in missing_tags}
            if not conflicted:
                continue
            ref = f"scan_end#{sid}@t{now}"
            for tag in conflicted:
                record.history.append(
                    HistoryEntry(
                        now,
                        "conflict_evidence",
                        f"盘点会话 {sid} 完整覆盖下未读到锁定件 {tag}，提出缺失证据",
                        [ref, f"missing#{tag}"],
                    )
                )
            self._substitute(record, now, ref, conflict_tag=next(iter(conflicted)))

    def _substitute(
        self, record: OrderRecord, now: int, ref: str, conflict_tag: str
    ):
        """冲突处理：先开替代保护；能立即切的在同一处理轮内提交。"""
        candidate, note = self._pick_candidate(
            record, exclude=set(record.protected_tags)
        )
        if candidate is None:
            # 原锁定件的归属仍然保留，但订单转待核并标明影响
            record.state = OrderState.PENDING_VERIFICATION
            record.impact = (
                f"锁定件 {conflict_tag} 与盘点/移交证据冲突，且无满足 "
                f"{record.sku} 条件的可信替代件；保留待核，未揪清实物去向前不承诺其他顾客"
            )
            record.history.append(
                HistoryEntry(now, "hold_pending", record.impact, [ref])
            )
            return

        self.open_substitution(record, candidate, note, now, ref)
        self.commit_substitution(record, now, ref)

    def open_substitution(
        self,
        record: OrderRecord,
        candidate: str,
        note: str,
        now: int,
        ref: str,
    ) -> None:
        """阶段一：替代件纳入保护，归属切换完成前两件都不对外释放。"""
        if candidate in self.reservations:
            raise StoreOperationError(
                f"替代件 {candidate} 已归属订单 {self.reservations[candidate]}"
            )
        record.substitute_tag = candidate
        record.protected_tags.add(candidate)
        self.reservations[candidate] = record.order_id
        record.state = OrderState.SUBSTITUTING
        record.history.append(
            HistoryEntry(
                now,
                "substitution_opened",
                f"启用替代实物 {candidate}（{note}）；切换完成前 {sorted(record.protected_tags)} 双向保护",
                [ref, *self._tag_refs(candidate, record.target_zone)],
            )
        )
    def commit_substitution(self, record: OrderRecord, now: int, ref: str) -> None:
        """阶段二：替代件转正，原锁定件释放归属（取走件由反向表终态保留）。"""
        if record.state is not OrderState.SUBSTITUTING or record.substitute_tag is None:
            raise StoreOperationError("没有进行中的替代切换")
        old_tag = record.bound_tag
        candidate = record.substitute_tag
        record.bound_tag = candidate
        record.substitute_tag = None
        if old_tag is not None and old_tag != candidate:
            record.protected_tags.discard(old_tag)
            if self.reservations.get(old_tag) == record.order_id:
                self.reservations.pop(old_tag, None)
        record.state = OrderState.LOCKED
        record.impact = None
        record.history.append(
            HistoryEntry(
                now,
                "substitution_committed",
                f"替代切换完成，订单改锁 {candidate}；原锁定件 {old_tag} 已释放归属",
                [ref],
            )
        )

    # ======================================================================
    # 补证后重新评估待核订单 / 查询
    # ======================================================================
    def reassess_pending(self, now: int, reason_ref: str):
        """新读数或新凭证到达后，尝试把待核订单恢复为锁定。"""
        for record in list(self.orders.values()):
            if record.state is not OrderState.PENDING_VERIFICATION:
                continue
            tag, note = self._pick_candidate(record, exclude=set())
            if tag is None:
                continue
            record.bound_tag = tag
            record.protected_tags = {tag}
            self.reservations[tag] = record.order_id
            record.state = OrderState.LOCKED
            record.impact = None
            record.history.append(
                HistoryEntry(
                    now,
                    "released_from_hold",
                    f"补证后找到可信实物 {tag}（{note}），解除待核并锁定",
                    [reason_ref, *self._tag_refs(tag, record.target_zone)],
                )
            )

    def order_view(self, order_id: str) -> OrderView:
        record = self._require(order_id)
        return record.view(self._deliverable(record))

    def _deliverable(self, record: OrderRecord) -> bool:
        if record.state is OrderState.PICKED_UP:
            return True
        if record.state is not OrderState.LOCKED or record.bound_tag is None:
            return False
        # 盘点未收束时，只要有明确实物（登记/确认/移入凭证）就仍可交付
        tag = record.bound_tag
        return tag in self.reservations and not self.engine.timelines[tag].picked_up

    # ---- 内部工具 --------------------------------------------------------
    def _require(self, order_id: str) -> OrderRecord:
        if order_id not in self.orders:
            raise StoreOperationError(f"未知订单: {order_id}")
        return self.orders[order_id]

    def _tag_refs(self, tag: str, zone: str, cutoff: int | None = None) -> list[str]:
        refs = [f"stock#{tag}->{self.config.stock.get(tag)}"]
        refs += [_read_ref(r) for r in self.engine.confirming_reads(tag, zone, cutoff)]
        refs += [
            _handoff_ref(e)
            for e in self.engine.timelines[tag].events
            if e.to_zone == zone and (cutoff is None or e.frame_ref <= cutoff)
        ]
        return refs

"""自提履约：锁货唯一性、柜台取走、替代切换、待核保护与并发双配。"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import threading
import unittest

from shopscan import (
    Bucket,
    OrderState,
    PickupMismatch,
    StoreOperationError,
    StoreService,
)

from helpers import frame, make_config


def back_complete(arrival, sid="full"):
    return [
        frame(arrival, arrival, arrival, "office", "scan_start", [sid, "back"]),
        frame(arrival + 1, arrival + 1, arrival + 1, "office",
              "coverage", [sid, "A", "complete"]),
        frame(arrival + 2, arrival + 2, arrival + 2, "office",
              "scan_end", [sid]),
    ]


class LockingTest(unittest.TestCase):
    def test_locks_bind_concrete_tags_and_never_overlap(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "display"]),
            frame(2, 1, 1, "online-hold", "lock", ["R2", "sku-44", "display"]),
        ])
        tags = {svc.query_order(o).bound_tag for o in ("R1", "R2")}
        self.assertEqual(tags, {"E02", "E04"})
        self.assertEqual(len(svc.orders.reservations), 2)
        self.assertEqual(len(set(svc.orders.reservations)), 2)

    def test_duplicate_order_lock_rejected(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "display"]),
        ])
        with self.assertRaises(StoreOperationError):
            svc.request_lock("R1", "sku-44", "display", 5)

    def test_pending_when_no_free_physical_unit(self):
        svc = StoreService(make_config())
        frames = [
            frame(i + 1, i, i, "online-hold", "lock",
                  [f"R{i}", "sku-44", "display"])
            for i in range(3)
        ]  # display 只有 E02、E04 两件 sku-44
        svc.ingest_all(frames)
        views = {o: svc.query_order(o) for o in ("R0", "R1", "R2")}
        self.assertEqual(
            sorted(v.state for v in views.values()),
            [OrderState.LOCKED, OrderState.LOCKED, OrderState.PENDING_VERIFICATION],
        )
        pending = next(v for v in views.values()
                       if v.state is OrderState.PENDING_VERIFICATION)
        self.assertFalse(pending.deliverable)
        self.assertIn("待核", pending.impact)


class PickupTest(unittest.TestCase):
    def test_pickup_wrong_tag_is_rejected(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "display"]),
        ])
        bound = svc.query_order("R1").bound_tag
        other = "E04" if bound == "E02" else "E02"
        with self.assertRaises(PickupMismatch):
            svc.request_pickup("R1", other, 5)

    def test_picked_up_tag_is_terminal_and_never_relocked(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "display"]),
        ])
        bound = svc.query_order("R1").bound_tag
        svc.request_pickup("R1", bound, 5)
        # 新订单不能把已取走的件再锁出去
        svc.request_lock("R2", "sku-44", "display", 6)
        r2 = svc.query_order("R2")
        self.assertNotEqual(r2.bound_tag, bound)
        # 终态反向表仍在，重复取走被拒绝
        with self.assertRaises(StoreOperationError):
            svc.request_pickup("R1", bound, 7)

    def test_pending_order_cannot_be_picked_up(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(i + 1, i, i, "online-hold", "lock",
                  [f"R{i}", "sku-44", "display"])
            for i in range(3)
        ])
        pending = next(
            o for o in ("R0", "R1", "R2")
            if svc.query_order(o).state is OrderState.PENDING_VERIFICATION
        )
        with self.assertRaises(StoreOperationError):
            svc.request_pickup(pending, "E02", 9)


class SubstitutionTest(unittest.TestCase):
    def test_relocate_conflict_switches_to_trusted_substitute(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "display"]),
            frame(2, 1, 1, "online-hold", "lock", ["R2", "sku-44", "display"]),
        ])
        bound_r2 = svc.query_order("R2").bound_tag
        # E01 凭凭证移入 display，成为可信替代池
        svc.ingest_all([
            frame(3, 2, 2, "clerk", "move", ["E01", "back", "display", "M7"]),
            frame(4, 3, 3, "office", "relocate", [bound_r2, "back", "C9"]),
        ])
        view = svc.query_order("R2")
        self.assertEqual(view.state, OrderState.LOCKED)
        self.assertEqual(view.bound_tag, "E01")
        kinds = [h.kind for h in view.history]
        self.assertIn("substitution_opened", kinds)
        self.assertIn("substitution_committed", kinds)
        # 原锁定件释放，替代件唯一归属 R2
        self.assertEqual(svc.reservation_of("E01"), "R2")
        self.assertIsNone(svc.reservation_of(bound_r2))

    def test_conflict_without_substitute_holds_order_and_keeps_protection(self):
        svc = StoreService(make_config())
        # back 只有 E01 一件 sku-44，先锁掉
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "back"]),
        ])
        bound = svc.query_order("R1").bound_tag
        svc.ingest_all([
            frame(2, 1, 1, "office", "relocate", [bound, "display", "C8"]),
        ])
        view = svc.query_order("R1")
        self.assertEqual(view.state, OrderState.PENDING_VERIFICATION)
        # 实物归属仍受保护，没有把它偷偷许给别人
        self.assertEqual(svc.reservation_of(bound), "R1")
        self.assertIn("替代件", view.impact)

    def test_backfilled_evidence_releases_hold_without_double_allocation(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "back"]),
            frame(2, 1, 1, "office", "relocate", ["E01", "display", "C8"]),
        ])
        self.assertEqual(svc.query_order("R1").state, OrderState.PENDING_VERIFICATION)
        # 读取器补帧：E03 是 sku-88 不匹配；E01 已移走 -> 仍待核
        svc.ingest_all([
            frame(3, 9, 2, "reader", "read", ["s1", "A", "E03", -40]),
            frame(4, 10, 3, "reader", "read", ["s1", "A", "E01", -40]),
        ])
        self.assertEqual(svc.query_order("R1").state, OrderState.PENDING_VERIFICATION)
        # 另一件 sku-44（E04）凭证移入 back，补证后解除待核
        svc.ingest_all([
            frame(5, 11, 4, "office", "relocate", ["E04", "back", "C9"]),
        ])
        view = svc.query_order("R1")
        self.assertEqual(view.state, OrderState.LOCKED)
        self.assertEqual(view.bound_tag, "E04")
        self.assertEqual(svc.reservation_of("E04"), "R1")

    def test_missing_evidence_at_scan_end_triggers_substitution(self):
        svc = StoreService(make_config())
        # E01 锁定在 back；完整覆盖扫不到 E01 -> 缺失证据，E04 可替代
        svc.ingest_all([
            frame(1, 0, 0, "clerk", "move", ["E04", "display", "back", "M3"]),
            frame(2, 1, 1, "online-hold", "lock", ["R1", "sku-44", "back"]),
            *back_complete(3),
        ])
        view = svc.query_order("R1")
        self.assertEqual(view.state, OrderState.LOCKED)
        self.assertEqual(view.bound_tag, "E04")
        self.assertIn("conflict_evidence", [h.kind for h in view.history])


class ConcurrencyTest(unittest.TestCase):
    def test_concurrent_lock_and_pickup_never_double_allocate(self):
        errors = []

        def worker(svc, fn):
            try:
                fn()
            except Exception as exc:  # 抢不到的一方允许失败，但不能双配
                errors.append(exc)

        for _ in range(25):
            svc = StoreService(make_config())
            svc.ingest_all([
                frame(1, 0, 0, "online-hold", "lock",
                      ["R1", "sku-44", "display"]),
            ])
            bound = svc.query_order("R1").bound_tag
            barrier = threading.Barrier(2)

            def pickup():
                barrier.wait()
                svc.request_pickup("R1", bound, 5)

            def lock_other():
                barrier.wait()
                svc.request_lock("R2", "sku-44", "display", 5)

            t1 = threading.Thread(target=worker, args=(svc, pickup))
            t2 = threading.Thread(target=worker, args=(svc, lock_other))
            t1.start(); t2.start(); t1.join(); t2.join()

            owners = list(svc.orders.reservations.values())
            self.assertEqual(len(owners), len(set(owners)))
            # R2 若锁定成功，绝不能拿到 R1 已取走/锁定的那件
            r2 = svc.query_order("R2")
            if r2.bound_tag is not None:
                self.assertNotEqual(r2.bound_tag, bound)


if __name__ == "__main__":
    unittest.main()

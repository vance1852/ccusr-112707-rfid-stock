"""换班续扫：新会话接原范围、补扫后缺失成立，以及柜台判定溯源。"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import unittest

from shopscan import Bucket, OrderState, StoreService

from helpers import frame, make_config


class ShiftContinuationTest(unittest.TestCase):
    def test_resume_then_complete_coverage_turns_unknown_into_missing(self):
        svc = StoreService(make_config())
        # 早班：back 只扫了 partial，E03 未读到，只能算未覆盖
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["day1", "back"]),
            frame(2, 1, 1, "office", "coverage", ["day1", "A", "partial"]),
            frame(3, 2, 2, "office", "scan_end", ["day1"]),
        ])
        first = svc.zone_count("back")
        self.assertIn(
            "E03", [e.tag for e in first.buckets[Bucket.UNKNOWN_UNCOVERED]]
        )
        self.assertEqual([r.sid for r in first.rescan], ["day1"])

        # 晚班续扫同一范围，完整覆盖仍未读到 E03 -> 真正可提缺失
        svc.ingest_all([
            frame(4, 5, 5, "office", "scan_start", ["day2", "back"]),
            frame(5, 6, 6, "office", "coverage", ["day2", "A", "complete"]),
            frame(6, 7, 7, "office", "scan_end", ["day2"]),
        ])
        second = svc.zone_count("back")
        self.assertTrue(second.fully_covered)
        self.assertIn("E03", [e.tag for e in second.buckets[Bucket.MISSING]])
        self.assertEqual(second.buckets[Bucket.UNKNOWN_UNCOVERED], [])

    def test_resume_read_resolves_missing_after_handoff_arrives(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["day1", "back"]),
            frame(2, 1, 1, "office", "coverage", ["day1", "A", "complete"]),
            frame(3, 2, 2, "office", "scan_end", ["day1"]),
        ])
        # E01、E03 都成了缺失
        missing = {e.tag for e in svc.zone_count("back").buckets[Bucket.MISSING]}
        self.assertEqual(missing, {"E01", "E03"})

        # 晚班拿到移交凭证：E01 不是缺失而是去了 display
        svc.ingest_all([
            frame(4, 5, 5, "clerk", "move", ["E01", "back", "display", "M5"]),
            frame(5, 6, 6, "office", "scan_start", ["day2", "back"]),
            frame(6, 7, 7, "office", "coverage", ["day2", "A", "complete"]),
            frame(7, 8, 8, "office", "scan_end", ["day2"]),
        ])
        count = svc.zone_count("back")
        self.assertEqual(
            [e.tag for e in count.buckets[Bucket.TRANSFERRED_OUT]], ["E01"]
        )
        self.assertEqual(
            [e.tag for e in count.buckets[Bucket.MISSING]], ["E03"]
        )


class ProvenanceTest(unittest.TestCase):
    def test_order_history_points_to_reads_and_vouchers(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "display"]),
            frame(2, 1, 1, "clerk", "move", ["E01", "back", "display", "M5"]),
        ])
        bound = svc.query_order("R1").bound_tag
        svc.request_pickup("R1", bound, 5)
        view = svc.query_order("R1")
        self.assertEqual(view.state, OrderState.PICKED_UP)
        all_refs = [ref for h in view.history for ref in h.refs]
        # 锁货依据是登记实物；取走依据指向具体帧与凭证
        self.assertTrue(any("lock/frame1" in r for r in all_refs))
        self.assertTrue(any("pickup:R1" in r for r in all_refs))

    def test_history_reflects_each_judgement_change(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "online-hold", "lock", ["R1", "sku-44", "back"]),
            frame(2, 1, 1, "office", "relocate", ["E01", "display", "C2"]),
            frame(3, 2, 2, "office", "relocate", ["E04", "back", "C3"]),
        ])
        view = svc.query_order("R1")
        kinds = [h.kind for h in view.history]
        self.assertEqual(
            kinds,
            ["locked", "conflict_evidence", "hold_pending", "released_from_hold"],
        )
        # 每一步都能追到具体读数/凭证/帧
        for entry in view.history:
            self.assertTrue(entry.refs)


if __name__ == "__main__":
    unittest.main()

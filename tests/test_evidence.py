"""证据引擎：串读分级、凭证时间线、四类库存桶、缺失资格与补扫段。"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import unittest

from shopscan import Bucket, Coverage, Grade, StoreService

from helpers import frame, make_config


class GradingTest(unittest.TestCase):
    def test_long_range_weak_read_of_neighbor_zone_is_cross_read(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["sx", "back"]),
            frame(2, 1, 1, "office", "scan_start", ["sy", "display"]),
            # E01 权威仍在 back；display 的长距天线 B 弱信号扫到 -> 串读
            frame(3, 2, 2, "reader", "read", ["sy", "B", "E01", -62]),
            # back 本区短距强信号 -> 确认
            frame(4, 3, 3, "reader", "read", ["sx", "A", "E01", -44]),
        ])
        grades = {(r.sid, r.tag): r.grade for r in svc.feed.reads}
        self.assertEqual(grades[("sy", "E01")], Grade.CROSS_READ)
        self.assertEqual(grades[("sx", "E01")], Grade.CONFIRMING)

    def test_same_antenna_after_handoff_confirms_instead_of_cross(self):
        # 移交凭证之后，同一根长距天线的达标读数就是本区确认（阈值 -55）
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["sy", "display"]),
            frame(2, 1, 1, "clerk", "move", ["E01", "back", "display", "M1"]),
            frame(3, 2, 2, "reader", "read", ["sy", "B", "E01", -50]),
        ])
        obs = svc.feed.reads[0]
        self.assertEqual(obs.grade, Grade.CONFIRMING)

    def test_weak_short_range_read_is_unverified(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["sx", "back"]),
            frame(2, 1, 1, "reader", "read", ["sx", "A", "E03", -61]),
        ])
        self.assertEqual(svc.feed.reads[0].grade, Grade.UNVERIFIED)


class TimelineTest(unittest.TestCase):
    def test_rfid_reads_never_move_a_tag_without_voucher(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["sx", "back"]),
            frame(2, 1, 1, "office", "scan_start", ["sy", "display"]),
            frame(3, 2, 2, "reader", "read", ["sy", "B", "E01", -62]),
            frame(4, 3, 3, "reader", "read", ["sx", "A", "E01", -44]),
        ])
        # 两处都扫到，但没有凭证，权威区位始终是 back，不允许跳区
        self.assertEqual(svc.engine.timelines["E01"].zone_at(9), "back")
        back = svc.zone_count("back")
        display = svc.zone_count("display")
        # back 凭本区强读数确认在架
        self.assertEqual(
            [e.tag for e in back.buckets[Bucket.CONFIRMED]], ["E01"]
        )
        # display 只拿到长距弱信号：保留为可能串读，绝不升为确认
        self.assertEqual(
            [e.tag for e in display.buckets[Bucket.POSSIBLE_CROSS]], ["E01"]
        )
        self.assertEqual(display.buckets[Bucket.CONFIRMED], [])
        self.assertEqual(display.buckets[Bucket.TRANSFERRED_OUT], [])

    def test_one_tag_two_reads_is_one_unit_of_stock(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["sx", "back"]),
            frame(2, 1, 1, "office", "scan_start", ["sy", "display"]),
            frame(3, 2, 2, "reader", "read", ["sx", "A", "E01", -44]),
            frame(4, 3, 3, "clerk", "move", ["E01", "back", "display", "M9"]),
            frame(5, 4, 4, "reader", "read", ["sy", "B", "E01", -50]),
        ])
        back = svc.zone_count("back")
        display = svc.zone_count("display")
        self.assertEqual(
            [e.tag for e in back.buckets[Bucket.TRANSFERRED_OUT]], ["E01"]
        )
        self.assertEqual(
            [e.tag for e in display.buckets[Bucket.CONFIRMED]], ["E01"]
        )
        # 在架确认口径下全店只入账一次：E01 在 display 是 CONFIRMED，
        # 在 back 是 TRANSFERRED_OUT（不是第二份在架库存）
        confirmed_tags = [
            e.tag
            for zc in (back, display)
            for e in zc.buckets[Bucket.CONFIRMED]
        ]
        self.assertEqual(confirmed_tags.count("E01"), 1)
        self.assertEqual(
            [e.tag for e in back.buckets[Bucket.TRANSFERRED_OUT]], ["E01"]
        )
        self.assertEqual(
            [e.tag for e in display.buckets[Bucket.CONFIRMED]], ["E01"]
        )


class MissingAndRescanTest(unittest.TestCase):
    def _fully_covered_back(self, arrival_start=1):
        a = arrival_start
        return [
            frame(a, a, a, "office", "scan_start", ["full", "back"]),
            frame(a + 1, a + 1, a + 1, "office", "coverage",
                  ["full", "A", "complete"]),
            frame(a + 2, a + 2, a + 2, "office", "scan_end", ["full"]),
        ]

    def test_missing_requires_complete_coverage(self):
        svc = StoreService(make_config())
        svc.ingest_all([
            frame(1, 0, 0, "office", "scan_start", ["part", "back"]),
            frame(2, 1, 1, "office", "coverage", ["part", "A", "partial"]),
            frame(3, 2, 2, "office", "scan_end", ["part"]),
        ])
        count = svc.zone_count("back")
        self.assertFalse(count.fully_covered)
        self.assertEqual(
            {e.tag for e in count.buckets[Bucket.UNKNOWN_UNCOVERED]},
            {"E01", "E03"},
        )
        self.assertEqual(count.buckets[Bucket.MISSING], [])
        self.assertEqual([r.antenna for r in count.rescan], ["A"])

    def test_complete_coverage_without_reads_is_real_missing(self):
        svc = StoreService(make_config())
        svc.ingest_all(self._fully_covered_back())
        count = svc.zone_count("back")
        self.assertTrue(count.fully_covered)
        missing = {e.tag for e in count.buckets[Bucket.MISSING]}
        self.assertEqual(missing, {"E01", "E03"})
        self.assertEqual(count.rescan, [])

    def test_rescan_distinguishes_uncovered_from_verified_empty(self):
        svc = StoreService(make_config())
        # back 完整覆盖：E03 读到 -> 确认；E01 没读到 -> 可提缺失（已核实的空位）
        frames = self._fully_covered_back()
        frames.append(frame(9, 9, 2, "reader", "read", ["full", "A", "E03", -40]))
        svc.ingest_all(frames)
        count = svc.zone_count("back")
        self.assertEqual(
            [e.tag for e in count.buckets[Bucket.CONFIRMED]], ["E03"]
        )
        self.assertEqual(
            [e.tag for e in count.buckets[Bucket.MISSING]], ["E01"]
        )
        self.assertEqual(count.buckets[Bucket.UNKNOWN_UNCOVERED], [])

    def test_handoff_out_blocks_missing_claim(self):
        svc = StoreService(make_config())
        frames = [
            frame(1, 0, 0, "clerk", "move", ["E01", "back", "display", "M2"]),
            *self._fully_covered_back(arrival_start=2),
        ]
        svc.ingest_all(frames)
        count = svc.zone_count("back")
        self.assertEqual(
            [e.tag for e in count.buckets[Bucket.TRANSFERRED_OUT]], ["E01"]
        )
        self.assertNotIn("E01", [e.tag for e in count.buckets[Bucket.MISSING]])


if __name__ == "__main__":
    unittest.main()

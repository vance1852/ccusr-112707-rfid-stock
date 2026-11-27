"""接入层：补帧归位、重发去重、扫描口径、协议拒收与链路状态。"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import unittest

from shopscan import Coverage, Grade
from shopscan.ingest import parse_frames

from helpers import archive_frames, frame, make_config, raw_frame
from shopscan import StoreService


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.config = make_config()

    def parse(self, frames):
        return parse_frames(frames, self.config)

    def test_backfilled_reads_keep_field_time_but_are_marked(self):
        frames = [
            frame(1, 0, 0, "office", "scan_start", ["s1", "back"]),
            frame(2, 1, 1, "reader", "read", ["s1", "A", "E03", -40]),
            frame(3, 5, 0, "reader", "link", ["offline"]),
            frame(4, 9, 3, "reader", "link", ["online"]),
            # 重连补交：received 晚于 captured，仍按现场时刻 t2 归位
            frame(5, 9, 2, "reader", "read", ["s1", "A", "E01", -41]),
        ]
        feed = self.parse(frames)
        backfilled = [r for r in feed.reads if r.backfilled]
        self.assertEqual([(r.tag, r.captured_at) for r in backfilled], [("E01", 2)])
        self.assertEqual(feed.reads[1].first_received, 9)
        self.assertFalse(feed.reads[0].backfilled)
        self.assertEqual(
            [(e.online, e.captured_at) for e in feed.link_events],
            [(False, 0), (True, 3)],
        )
        self.assertIsNone(feed.reader_online_at(0 - 1))
        self.assertFalse(feed.reader_online_at(2))
        self.assertTrue(feed.reader_online_at(3))

    def test_duplicate_reads_merge_into_one_observation(self):
        frames = [
            frame(1, 0, 0, "office", "scan_start", ["s1", "back"]),
            frame(2, 1, 1, "reader", "read", ["s1", "A", "E01", -40]),
            frame(3, 2, 1, "reader", "read", ["s1", "A", "E01", -40]),
        ]
        feed = self.parse(frames)
        self.assertEqual(len(feed.reads), 1)
        self.assertEqual(feed.reads[0].frame_refs, [2, 3])

    def test_session_window_rejects_reads_outside_scope(self):
        frames = [
            frame(1, 0, 5, "office", "scan_start", ["s1", "back"]),
            frame(2, 6, 6, "office", "scan_end", ["s1"]),
            # captured 落在开始之前：属于本会话的数据但口径外
            frame(3, 7, 4, "reader", "read", ["s1", "A", "E01", -40]),
        ]
        feed = self.parse(frames)
        session = feed.sessions["s1"]
        self.assertTrue(session.closed)
        self.assertFalse(session.covers(4))
        self.assertTrue(session.covers(5))
        # parse_frames 只负责解码；分级由证据引擎给出，口径外读数判未证实
        svc = StoreService(self.config)
        svc.feed = feed
        svc.engine.feed = feed
        svc.engine.refresh()
        self.assertEqual(feed.reads[0].grade, Grade.UNVERIFIED)

    def test_coverage_takes_last_declaration_per_antenna(self):
        frames = [
            frame(1, 0, 0, "office", "scan_start", ["s1", "display"]),
            frame(2, 1, 1, "office", "coverage", ["s1", "B", "partial"]),
            frame(3, 2, 2, "office", "coverage", ["s1", "B", "complete"]),
            frame(4, 3, 3, "office", "coverage", ["s1", "C", "partial"]),
        ]
        feed = self.parse(frames)
        by_antenna = {c.antenna: c.coverage for c in feed.coverage}
        self.assertEqual(by_antenna["B"], Coverage.COMPLETE)
        self.assertEqual(by_antenna["C"], Coverage.PARTIAL)

    def test_protocol_violations_become_notices_not_crashes(self):
        good = frame(1, 0, 0, "office", "scan_start", ["s1", "back"])
        bad_width = raw_frame(2, 1, 1, "reader", "read", ["s1", "A", "E01"])
        unknown_antenna = frame(3, 2, 2, "office", "coverage", ["s1", "Z", "complete"])
        orphan_read = frame(4, 3, 3, "reader", "read", ["nope", "A", "E01", -40])
        feed = self.parse([good, bad_width, unknown_antenna, orphan_read])
        codes = {n.code for n in feed.notices}
        self.assertEqual(codes, {"bad_frame", "antenna_not_in_zone", "unknown_session"})
        # 好帧仍然在
        self.assertIn("s1", feed.sessions)

    def test_archive_feed_has_no_notices(self):
        feed = self.parse(archive_frames())
        self.assertEqual(feed.notices, [])
        self.assertEqual(set(feed.sessions), {"sx", "sy"})
        self.assertTrue(all(s.closed for s in feed.sessions.values()))


if __name__ == "__main__":
    unittest.main()

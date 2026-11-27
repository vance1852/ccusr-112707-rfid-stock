"""用 data/frames.jsonl 的完整叙事端到端核对业务语义。

叙事要点：
  sx(back)、sy(display) 两会话并行；读取器掉线后补交 E03/E02 旧扫描；
  E01 先在 back 被确认，又被 display 长距天线弱信号串读，随后凭 M55 移交；
  R21 锁 display 的 sku-44 并取走 E02；R22 锁 E04 后 E04 凭 C201 调回 back，
  R22 改由凭证调入 display 的 E01 替代履约。
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
import unittest

from shopscan import Bucket, Grade, OrderState, StoreService

from helpers import archive_frames, make_config


class ArchiveStoryTest(unittest.TestCase):
    def setUp(self):
        self.svc = StoreService(make_config())
        self.svc.ingest_all(archive_frames())

    def test_backfills_are_marked_and_time_ordered(self):
        by_tag = {r.tag: r for r in self.svc.feed.reads}
        self.assertTrue(by_tag["E03"].backfilled)
        self.assertTrue(by_tag["E02"].backfilled)
        # 补帧按现场时刻归位：E03 属于 sx 窗口（t4 在 0..9 内）
        sx = self.svc.feed.sessions["sx"]
        self.assertTrue(sx.covers(by_tag["E03"].captured_at))
        self.assertEqual(by_tag["E03"].grade, Grade.CONFIRMING)
        # E02 的补帧落在 sy 窗口内并被 display 的 C 确认
        self.assertEqual(by_tag["E02"].grade, Grade.CONFIRMING)

    def test_cross_read_vs_confirming_vs_unverified(self):
        grades = {(r.sid, r.antenna, r.tag): r.grade for r in self.svc.feed.reads}
        self.assertEqual(grades[("sy", "B", "E01")], Grade.CROSS_READ)
        self.assertEqual(grades[("sx", "A", "E01")], Grade.CONFIRMING)
        self.assertEqual(grades[("sy", "B", "E04")], Grade.CONFIRMING)

    def test_no_tag_is_double_counted_across_zones(self):
        back = self.svc.zone_count("back")
        display = self.svc.zone_count("display")
        back_tags = _all_tags(back)
        display_tags = _all_tags(display)
        # E01 两处都有读数，但只在 display 计为在架，back 计为移出
        self.assertIn("E01", back_tags & display_tags)
        self.assertEqual(
            [e.tag for e in back.buckets[Bucket.TRANSFERRED_OUT]], ["E01"]
        )
        self.assertEqual(
            [e.tag for e in display.buckets[Bucket.CONFIRMED]],
            ["E01"],  # E02 已取走进 PICKED_UP
        )

    def test_picked_up_and_relocated_tags_are_classified_correctly(self):
        display = self.svc.zone_count("display")
        back = self.svc.zone_count("back")
        self.assertEqual(
            [e.tag for e in display.buckets[Bucket.PICKED_UP]], ["E02"]
        )
        self.assertEqual(
            [e.tag for e in display.buckets[Bucket.TRANSFERRED_OUT]], ["E04"]
        )
        self.assertIn("E04", [e.tag for e in back.buckets[Bucket.CONFIRMED]])
        # E04 的移出判定必须带 C201 凭证引用
        e04 = next(e for e in display.buckets[Bucket.TRANSFERRED_OUT])
        self.assertTrue(any("C201" in r for r in e04.refs))

    def test_partial_coverage_blocks_missing_and_names_rescan_segment(self):
        for zone, antenna in (("back", "A"), ("display", "C")):
            count = self.svc.zone_count(zone)
            self.assertFalse(count.fully_covered)
            self.assertEqual([r.antenna for r in count.rescan], [antenna])
            self.assertEqual(count.buckets[Bucket.MISSING], [])

    def test_r21_picks_up_concrete_tag_and_terminal_holds(self):
        view = self.svc.query_order("R21")
        self.assertEqual(view.state, OrderState.PICKED_UP)
        self.assertEqual(view.bound_tag, "E02")
        self.assertTrue(view.deliverable)
        # 取走件终态归属仍在，后续任何锁货都拿不到 E02
        self.assertEqual(self.svc.reservation_of("E02"), "R21")

    def test_r22_substitutes_away_from_relocated_e04_to_e01(self):
        view = self.svc.query_order("R22")
        self.assertEqual(view.state, OrderState.LOCKED)
        self.assertEqual(view.bound_tag, "E01")
        self.assertTrue(view.deliverable)
        kinds = [h.kind for h in view.history]
        self.assertEqual(
            kinds,
            ["locked", "conflict_evidence",
             "substitution_opened", "substitution_committed"],
        )
        # E04 已释放归属（仅移区，未取走）；E01 唯一归属 R22
        self.assertIsNone(self.svc.reservation_of("E04"))
        self.assertEqual(self.svc.reservation_of("E01"), "R22")

    def test_no_tag_has_two_owners_at_end_of_story(self):
        owners = self.svc.orders.reservations
        self.assertEqual(len(owners), len(set(owners.values())))
        self.assertEqual(dict(sorted(owners.items())),
                         {"E01": "R22", "E02": "R21"})

    def test_desk_can_trace_what_changed_each_judgement(self):
        view = self.svc.query_order("R22")
        refs = [r for h in view.history for r in h.refs]
        # 替代决定能追到 M55 移交凭证；冲突能追到 C201
        self.assertTrue(any("M55" in r for r in refs))
        self.assertTrue(any("C201" in r for r in refs))
        # 历史决策不引用晚于决策帧才到达的证据
        locked_refs = view.history[0].refs
        self.assertFalse(any("frame19" in r or "frame17" in r for r in locked_refs))


def _all_tags(count):
    return {
        e.tag
        for bucket_evs in count.buckets.values()
        for e in bucket_evs
    }


if __name__ == "__main__":
    unittest.main()

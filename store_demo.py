"""门店盘点与自提履约回放演示。

按接收顺序回放 data/frames.jsonl，打印：
  1. 读取器补帧与重发去重后的读数分级；
  2. 各区位的四类库存桶、覆盖口径与补扫段；
  3. 自提订单状态、实物归属与判定溯源。

用法：
    python3 store_demo.py [--root PATH]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from device_replay import read_frames
from shopscan import Bucket, OrderState, SiteConfig, StoreService

BUCKET_TITLE = {
    Bucket.CONFIRMED: "区内已确认",
    Bucket.POSSIBLE_CROSS: "可能串读",
    Bucket.UNVERIFIED_SCAN: "未证实扫到",
    Bucket.MISSING: "可提出缺失",
    Bucket.UNKNOWN_UNCOVERED: "未覆盖（缺位无意义）",
    Bucket.TRANSFERRED_OUT: "凭证已移出",
    Bucket.PICKED_UP: "已取走",
}

ORDER_TITLE = {
    OrderState.LOCKED: "已锁货",
    OrderState.PICKED_UP: "已取走",
    OrderState.PENDING_VERIFICATION: "保留待核",
    OrderState.SUBSTITUTING: "替代切换中",
    OrderState.REJECTED: "已拒收",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="回放门店盘点与自提履约消息")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()

    config = SiteConfig.load(args.root / "data" / "site.json")
    service = StoreService(config)
    result = service.ingest_all(list(read_frames(args.root)))

    print("== 接入情况 ==")
    print(f"已接收帧: {result.accepted}，问题帧: {len(result.notices)}")
    for notice in result.notices:
        print(f"  [frame{notice.frame_ref}] {notice.code}: {notice.detail}")

    print("\n== 读数证据（补帧按现场时刻归位，重发已合并）==")
    for obs in service.feed.reads:
        flag = "补帧" if obs.backfilled else "实时"
        print(
            f"  会话 {obs.sid} 天线 {obs.antenna} 货签 {obs.tag} "
            f"{obs.dbm}dBm 现场 t{obs.captured_at}（{flag}，"
            f"帧 {obs.frame_refs}）-> {obs.grade.value}"
        )

    print("\n== 区位盘点 ==")
    for count in service.all_zone_counts():
        cover = "完整覆盖" if count.fully_covered else "覆盖不完整"
        print(f"[{count.zone}] {cover}")
        for bucket, evidences in count.buckets.items():
            if not evidences:
                continue
            tags = ", ".join(e.tag for e in evidences)
            print(f"  {BUCKET_TITLE[bucket]}（{bucket.value}）: {tags}")
        if count.rescan:
            print("  需要补扫:")
            for segment in count.rescan:
                owner = f"，原会话 {segment.sid}" if segment.sid else ""
                print(f"    - 天线 {segment.antenna}（{segment.coverage.value}）{owner}：{segment.detail}")
        else:
            print("  无需补扫")

    print("\n== 自提订单 ==")
    for order_id in sorted(service.orders.orders):
        view = service.query_order(order_id)
        print(
            f"[{order_id}] {ORDER_TITLE[view.state]} "
            f"SKU {view.sku} 目标区 {view.target_zone} "
            f"实物 {view.bound_tag or '-'} 可交付={view.deliverable}"
        )
        if view.impact:
            print(f"  影响: {view.impact}")
        for entry in view.history:
            refs = "; ".join(entry.refs)
            print(f"  t{entry.at} {entry.kind}: {entry.detail}")
            print(f"      依据: {refs}")

    print("\n== 实物归属（同物不得双配）==")
    print(json.dumps(
        dict(sorted(service.orders.reservations.items())),
        ensure_ascii=False,
    ))


if __name__ == "__main__":
    main()

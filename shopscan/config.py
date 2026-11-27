"""门店现场配置：区位、天线、读取器口径、货签登记与线协议字段。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .errors import ProtocolError
from .types import HandoffKind


@dataclass(frozen=True)
class SiteConfig:
    zones: dict[str, dict[str, list[str]]]
    """zone -> {"antennas": [...], "adjacent": [...]}。"""

    items: dict[str, str]
    """货签 -> SKU。"""

    reader_profiles: dict[str, dict[str, str]]
    """天线 -> {"range": "short"|"long"}。"""

    stock: dict[str, str]
    """货签 -> 登记区位。"""

    order_channels: tuple[str, ...]
    wire_fields: dict[str, tuple[str, ...]]
    """消息类型 -> 载荷字段名顺序。"""

    # ---- 区位 / 天线查询 -------------------------------------------------
    def zone_of_antenna(self, antenna: str) -> str:
        for zone, spec in self.zones.items():
            if antenna in spec["antennas"]:
                return zone
        raise ProtocolError(f"未登记的天线: {antenna}")

    def antennas_of(self, zone: str) -> list[str]:
        return list(self.zones[zone]["antennas"])

    def adjacent(self, zone: str) -> list[str]:
        return list(self.zones[zone].get("adjacent", []))

    def is_long_range(self, antenna: str) -> bool:
        return self.reader_profiles.get(antenna, {}).get("range") == "long"

    # ---- 货物查询 --------------------------------------------------------
    def sku_of(self, tag: str) -> str:
        if tag not in self.items:
            raise ProtocolError(f"未登记的货签: {tag}")
        return self.items[tag]

    def tags_for_sku(self, sku: str, zone: str | None = None) -> list[str]:
        tags = [t for t, s in self.items.items() if s == sku]
        if zone is not None:
            tags = [t for t in tags if self.stock.get(t) == zone]
        return sorted(tags)

    # ---- 线协议 ----------------------------------------------------------
    def payload_width(self, msg_type: str) -> int:
        if msg_type not in self.wire_fields:
            raise ProtocolError(f"未登记的消息类型: {msg_type}")
        return len(self.wire_fields[msg_type])

    def check_frame(self, frame: dict) -> None:
        args = frame.get("args")
        if not isinstance(args, list):
            raise ProtocolError(f"帧 {frame.get('arrival')} 缺少 args 列表")
        if len(args) != self.payload_width(frame["type"]):
            raise ProtocolError(
                f"帧 {frame['arrival']} 类型 {frame['type']} 载荷宽度不符: "
                f"{len(args)} != {self.payload_width(frame['type'])}"
            )
        if not frame.get("source") or not isinstance(frame.get("captured"), int):
            raise ProtocolError(f"帧 {frame.get('arrival')} 信封字段缺失")

    # ---- 构造 ------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "SiteConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            zones=raw["zones"],
            items=raw["items"],
            reader_profiles=raw["reader_profiles"],
            stock=raw["stock"],
            order_channels=tuple(raw["order_channels"]),
            wire_fields={k: tuple(v.split()) for k, v in raw["wire_fields"].items()},
        )


# 各移交消息对应的内部类型
HANDOFF_KIND_BY_TYPE: dict[str, HandoffKind] = {
    "move": HandoffKind.MOVE,
    "relocate": HandoffKind.RELOCATE,
    "pickup": HandoffKind.PICKUP,
}

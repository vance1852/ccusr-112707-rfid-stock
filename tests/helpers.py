"""测试辅助：从字段列表构造现场帧，与 site.json 的线协议一致。"""
from pathlib import Path

from device_replay import ROOT, load_profile, read_frames
from shopscan import SiteConfig, StoreService

ROOT = Path(ROOT)


def make_config() -> SiteConfig:
    return SiteConfig.load(ROOT / "data" / "site.json")


def make_service() -> StoreService:
    return StoreService(make_config())


def frame(arrival, received, captured, source, msg_type, args):
    profile = load_profile()
    width = len(profile["wire_fields"][msg_type].split())
    assert len(args) == width, f"{msg_type} 需要 {width} 个字段，实际 {len(args)}"
    return raw_frame(arrival, received, captured, source, msg_type, args)


def raw_frame(arrival, received, captured, source, msg_type, args):
    """不做字段宽度校验的构造器，专供协议拒收测试使用。"""
    return {
        "arrival": arrival,
        "received": received,
        "captured": captured,
        "source": source,
        "type": msg_type,
        "args": args,
    }


def archive_frames():
    return list(read_frames(ROOT))

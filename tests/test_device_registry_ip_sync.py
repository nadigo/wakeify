"""Tests for device profile IP sync from mDNS discovery."""

from alarm_playback.config import DeviceProfile
from alarm_playback.models import DiscoveryResult
from device_registry import DeviceRegistry


class _FakeConfig:
    def __init__(self, targets):
        self.targets = targets
        self.saved = False

    def save_device_profiles(self):
        self.saved = True


def test_sync_profile_updates_ip_port_and_cpath():
    config = _FakeConfig(
        [
            DeviceProfile(
                name="PHANTOM",
                instance_name="Phantom98dB-N40X01166TQ9A",
                ip="192.168.1.66",
                port=80,
                cpath="/spotifyconnect/zeroconf",
            )
        ]
    )
    registry = DeviceRegistry(config)
    profile = config.targets[0]
    discovery = DiscoveryResult(
        ip="192.168.1.70",
        port=80,
        cpath="/spotifyconnect/zeroconf",
        instance_name="Phantom98dB-N40X01166TQ9A",
        txt_records={},
    )

    assert registry.profile_matches_discovery(profile, discovery)
    assert registry.sync_profile_from_discovery(profile, discovery) is True
    assert profile.ip == "192.168.1.70"
    assert profile.instance_name == "Phantom98dB-N40X01166TQ9A"


def test_discover_live_endpoint_prefers_mdns_over_stale_cache(monkeypatch):
    config = _FakeConfig(
        [
            DeviceProfile(
                name="PHANTOM",
                instance_name="Phantom98dB-N40X01166TQ9A",
                ip="192.168.1.66",
                port=80,
                cpath="/spotifyconnect/zeroconf",
            )
        ]
    )
    registry = DeviceRegistry(config)
    live = DiscoveryResult(
        ip="192.168.1.70",
        port=80,
        cpath="/spotifyconnect/zeroconf",
        instance_name="Phantom98dB-N40X01166TQ9A",
        txt_records={},
    )

    monkeypatch.setattr(
        "device_registry.mdns_discover_connect",
        lambda *_args, **_kwargs: live,
    )
    monkeypatch.setattr(
        "device_registry.discover_all_connect_devices",
        lambda *_args, **_kwargs: [],
    )

    endpoint = registry.discover_live_endpoint(config.targets[0], timeout_s=0.1)
    assert endpoint is not None
    assert endpoint.ip == "192.168.1.70"


def test_sync_profile_no_change_when_ip_matches():
    config = _FakeConfig(
        [
            DeviceProfile(
                name="PHANTOM",
                instance_name="Phantom98dB-N40X01166TQ9A",
                ip="192.168.1.70",
                port=80,
                cpath="/spotifyconnect/zeroconf",
            )
        ]
    )
    registry = DeviceRegistry(config)
    profile = config.targets[0]
    discovery = DiscoveryResult(
        ip="192.168.1.70",
        port=80,
        cpath="/spotifyconnect/zeroconf",
        instance_name="Phantom98dB-N40X01166TQ9A",
        txt_records={},
    )

    assert registry.sync_profile_from_discovery(profile, discovery) is False

"""An alarm whose music never starts must fail on every route, so the local backup runs."""

import pytest

from alarm_playback import fallback, orchestrator
from alarm_playback.config import AlarmPlaybackConfig, DeviceProfile, SpotifyAuth, Timings
from alarm_playback.models import CloudDevice, DiscoveryResult

SPEAKER = CloudDevice(id="1", name="Speaker", is_active=True)

# Number of device lookups that come back empty before the speaker appears
ROUTES = {"webapi_direct": 0, "primary_ip_wakeup": 1, "primary_adduser_immediate": 2, "primary": 3}


@pytest.fixture
def play(monkeypatch):
    def _play(empty_lookups, confirmed):
        cfg = AlarmPlaybackConfig(
            spotify=SpotifyAuth(client_id="i", client_secret="s", refresh_token="r"),
            targets=[DeviceProfile(name="Speaker")],
            timings=Timings(adduser_wait_after_s=0, debounce_after_seen_s=0.1),
            context_uri="spotify:playlist:x",
        )
        engine = orchestrator.AlarmPlaybackEngine(cfg)
        lookups = iter([[]] * empty_lookups)
        starts = []
        monkeypatch.setattr(engine.api, "get_devices", lambda force_refresh: next(lookups, [SPEAKER]))
        monkeypatch.setattr(engine.api, "speaker_login_creds", lambda: {})
        monkeypatch.setattr(engine.api.token_manager, "refresh_token_if_needed", lambda: None)
        monkeypatch.setattr(engine, "_playback_confirm_deadline_s", lambda: 0.3)
        found = DiscoveryResult(ip="10.0.0.2", port=80, cpath="/zc", instance_name="Speaker")
        for name, value in {
            "mdns_discover_connect": found, "get_info": True, "add_user": True,
            "can_sign_in_speakers": True, "stage_device": None, "verify_device_ready": confirmed,
        }.items():
            monkeypatch.setattr(orchestrator, name, lambda *a, _v=value, **k: _v)
        monkeypatch.setattr(orchestrator, "start_play", lambda *a, **k: starts.append(1))
        monkeypatch.setattr(fallback, "_wake_device_via_ip", lambda *a: True)
        monkeypatch.setattr("alarm_playback.zeroconf_client.get_device_info", lambda *a, **k: None)
        return engine, starts
    return _play


@pytest.mark.parametrize("branch, empty", ROUTES.items())
def test_confirmed_playback_succeeds(play, branch, empty):
    engine, _ = play(empty, confirmed=True)
    assert engine.play_alarm("Speaker").branch == branch


@pytest.mark.parametrize("empty", ROUTES.values(), ids=ROUTES.keys())
def test_unconfirmed_playback_fails_once(play, empty):
    engine, starts = play(empty, confirmed=False)
    with pytest.raises(RuntimeError, match="music never started"):
        engine.play_alarm("Speaker")
    assert len(starts) == 1

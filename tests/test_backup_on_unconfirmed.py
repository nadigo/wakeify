"""run_alarm starts the local backup when the engine reports that music never started."""

import importlib
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("fallback", [True, False])
def test_backup_starts(monkeypatch, tmp_path, fallback):
    monkeypatch.setenv("BASE_DIR", str(tmp_path))
    main = importlib.import_module("main")
    from alarm_playback.config import DeviceProfile
    from alarm_playback.orchestrator import AlarmFailedError

    def _fail(_name):
        raise AlarmFailedError("music never started")

    started = []
    monkeypatch.setattr(main, "alarm_config", SimpleNamespace(targets=[DeviceProfile(name="S")]))
    monkeypatch.setattr(main, "DEVICES_FILE", tmp_path / "devices.json")
    monkeypatch.setattr(main, "_reconcile_device_profile", lambda *a, **k: None)
    monkeypatch.setattr(main, "AlarmPlaybackEngine", lambda cfg: SimpleNamespace(play_alarm=_fail))
    monkeypatch.setattr(main, "_local_backup_folder", lambda: tmp_path)
    monkeypatch.setattr(main, "_list_audio_files", lambda folder: [tmp_path / "a.mp3"])
    monkeypatch.setitem(main.local_backup_settings, "enabled", True)
    monkeypatch.setitem(main.local_backup_settings, "device_name", "S")
    monkeypatch.setitem(main.local_backup_settings, "device_ip", "10.0.0.2")
    monkeypatch.setattr(main, "_try_airplay_bridge_playback", lambda *a: started.append(a) or True)
    monkeypatch.setattr("alarm_config.save_metrics", lambda m: None)

    main.run_alarm({"id": "a", "device_name": "S", "playlist_uri": "spotify:playlist:x", "fallback": fallback})

    assert len(started) == (1 if fallback else 0)
    assert main.last_playback_result["success"] is fallback

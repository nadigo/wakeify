"""The health check must report a speaker that is missing from Spotify, even if it is reachable."""

import importlib

import pytest


@pytest.mark.parametrize("permitted, hint", [(False, "reconnect Spotify"), (True, "open the Spotify app")])
@pytest.mark.parametrize("visible", [True, False])
def test_missing_speaker(monkeypatch, tmp_path, permitted, hint, visible):
    monkeypatch.setenv("BASE_DIR", str(tmp_path))
    main = importlib.import_module("main")
    devices = [{"name": "PHANTOM", "id": "1"}] if visible else []
    monkeypatch.setattr(main, "alarms", [{"id": "a", "device_name": "PHANTOM", "hour": 6, "minute": 45}])
    monkeypatch.setattr(main, "get_spotify_client", lambda: object())
    monkeypatch.setattr(main, "_retry_spotify_api", lambda *a, **k: {"devices": devices})
    monkeypatch.setattr(main, "can_sign_in_speakers", lambda: permitted)
    monkeypatch.setattr("alarm_playback.discovery.discover_all_connect_devices", lambda timeout_s: [])

    result = main.run_health_check()

    if visible:
        assert result["overall_status"] == "healthy" and not result["issues"]
    else:
        assert result["overall_status"] == "warning"
        assert hint in result["issues"][0]

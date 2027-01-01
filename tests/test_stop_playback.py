"""Stop must always stop the local backup, whatever state Spotify is in."""

import asyncio
import importlib
import threading

import pytest
import spotipy
from fastapi import HTTPException


@pytest.fixture
def main(tmp_path, monkeypatch):
    monkeypatch.setenv("BASE_DIR", str(tmp_path))
    module = importlib.import_module("main")
    monkeypatch.setattr(module, "get_spotify_client", lambda: object())
    yield module
    module._stop_airplay_bridge()


def _start_backup(main):
    """Stand-in for the AirPlay worker: runs until the stop event is set."""
    main.airplay_stop_event.clear()
    thread = threading.Thread(target=main.airplay_stop_event.wait, daemon=True)
    main.airplay_bridge_thread = thread
    main.airplay_bridge_state["running"] = True
    thread.start()
    return thread


def _raise(error):
    def _call(*_args, **_kwargs):
        raise error
    return _call


@pytest.mark.parametrize(
    "spotify_call",
    [
        lambda *a, **k: None,
        lambda *a, **k: {"is_playing": False},
        lambda *a, **k: {"is_playing": True},
        _raise(spotipy.SpotifyException(404, -1, "No active device")),
        _raise(spotipy.SpotifyException(500, -1, "Spotify down")),
        _raise(EOFError()),
    ],
    ids=["idle", "paused", "playing", "no_device", "spotify_error", "auth_lost"],
)
def test_stop_ends_local_backup(main, monkeypatch, spotify_call):
    monkeypatch.setattr(main, "_retry_spotify_api", spotify_call)
    thread = _start_backup(main)

    result = asyncio.run(main.stop_current_playback())

    thread.join(timeout=2)
    assert not thread.is_alive()
    assert main.airplay_bridge_state["running"] is False
    assert result["status"] == "success"


def test_spotify_failure_still_reported_without_backup(main, monkeypatch):
    monkeypatch.setattr(
        main, "_retry_spotify_api", _raise(spotipy.SpotifyException(500, -1, "Spotify down"))
    )
    with pytest.raises(HTTPException):
        asyncio.run(main.stop_current_playback())


def test_nothing_playing(main, monkeypatch):
    monkeypatch.setattr(main, "_retry_spotify_api", lambda *a, **k: None)
    assert asyncio.run(main.stop_current_playback())["status"] == "info"

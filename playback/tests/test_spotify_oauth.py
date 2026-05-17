"""Tests for Spotify OAuth PKCE helpers."""

import json
import os

import pytest

from alarm_playback.spotify_oauth import (
    OAUTH_PENDING_FILE,
    clear_oauth_pending,
    create_spotify_oauth,
    validate_oauth_state,
)
from alarm_playback.token_storage import SPOTIFY_OAUTH_SCOPE


@pytest.fixture(autouse=True)
def _spotify_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "test_id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "test_secret")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "https://127.0.0.1/callback")
    monkeypatch.setenv("BASE_DIR", str(tmp_path))
    import alarm_playback.spotify_oauth as oauth_mod

    oauth_mod._oauth_singleton = None
    clear_oauth_pending()
    yield
    oauth_mod._oauth_singleton = None
    clear_oauth_pending()


def test_authorize_url_includes_pkce_and_state():
    oauth = create_spotify_oauth()
    url = oauth.get_authorize_url()
    assert "code_challenge=" in url
    assert "code_challenge_method=S256" in url
    assert "state=" in url

    with open(OAUTH_PENDING_FILE, encoding="utf-8") as f:
        pending = json.load(f)
    assert pending.get("code_verifier")
    assert pending.get("state")
    assert validate_oauth_state(pending["state"])


def test_validate_oauth_state_rejects_wrong_value():
    oauth = create_spotify_oauth()
    oauth.get_authorize_url()
    assert not validate_oauth_state("wrong-state")


def test_second_authorize_url_rotates_state():
    """Page reload must not call get_authorize_url(); a second call invalidates the first login."""
    oauth = create_spotify_oauth()
    oauth.get_authorize_url()
    with open(OAUTH_PENDING_FILE, encoding="utf-8") as f:
        first_state = json.load(f)["state"]
    oauth.get_authorize_url()
    assert not validate_oauth_state(first_state)


def test_scope_includes_collaborative_playlists():
    assert "playlist-read-collaborative" in SPOTIFY_OAUTH_SCOPE
    assert "user-read-currently-playing" in SPOTIFY_OAUTH_SCOPE


def test_cloud_device_restricted_not_controllable():
    from alarm_playback.models import CloudDevice

    d = CloudDevice(
        id="1",
        name="Speaker",
        is_active=True,
        is_restricted=True,
    )
    assert not d.is_controllable_via_web_api()

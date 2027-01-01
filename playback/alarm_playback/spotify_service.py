"""
Unified Spotify access for Wakeify (web UI, alarms, health checks).

Single OAuth manager, one TokenManager/SpotifyApiWrapper pair, one optional Spotipy client.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from typing import Any, Dict, List, Optional

import spotipy
from spotipy import Spotify

from alarm_playback.config import SpotifyAuth
from alarm_playback.models import CloudDevice
from alarm_playback.spotify_api import SpotifyApiWrapper, TokenManager
from alarm_playback.spotify_oauth import get_spotify_oauth, reset_spotify_oauth_singleton
from alarm_playback.token_storage import TOKEN_FILE_PATH, normalize_scope, token_file_lock

logger = logging.getLogger(__name__)

REFRESH_MARGIN_S = 300

_service_lock = threading.RLock()
_token_manager: Optional[TokenManager] = None
_api_wrapper: Optional[SpotifyApiWrapper] = None
_spotify_client: Optional[Spotify] = None


def _normalize_token_for_save(token: Dict[str, Any]) -> Dict[str, Any]:
    token = dict(token)
    if not token.get("expires_at") and token.get("expires_in") is not None:
        token["expires_at"] = time.time() + int(token["expires_in"])
    token["scope"] = normalize_scope(token.get("scope"))
    return token


def load_token() -> Optional[Dict[str, Any]]:
    with token_file_lock:
        try:
            if os.path.exists(TOKEN_FILE_PATH):
                with open(TOKEN_FILE_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load token: {e}")
        return None


def save_token(token: Dict[str, Any]) -> None:
    with token_file_lock:
        try:
            token = _normalize_token_for_save(token)
            tmp_path = TOKEN_FILE_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(token, f, indent=2)
            if os.path.exists(TOKEN_FILE_PATH):
                try:
                    shutil.copy2(TOKEN_FILE_PATH, TOKEN_FILE_PATH + ".bak")
                except OSError:
                    pass
            os.replace(tmp_path, TOKEN_FILE_PATH)
            try:
                os.chmod(TOKEN_FILE_PATH, 0o600)
            except OSError:
                pass
        except Exception as e:
            logger.error(f"Failed to save token: {e}")


def refresh_token_if_needed(token: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Refresh access token when within REFRESH_MARGIN_S of expiry."""
    token = token or load_token()
    if not token or "refresh_token" not in token:
        return None

    if time.time() <= token.get("expires_at", 0) - REFRESH_MARGIN_S:
        if not token.get("scope") or not str(token.get("scope", "")).strip():
            save_token(token)
        return token

    oauth = get_spotify_oauth()
    last_error = None
    for attempt in range(3):
        try:
            new_token = oauth.refresh_access_token(token["refresh_token"])
            if new_token:
                if "refresh_token" not in new_token:
                    new_token["refresh_token"] = token["refresh_token"]
                if not new_token.get("scope") or not str(new_token.get("scope", "")).strip():
                    if token.get("scope"):
                        new_token["scope"] = token["scope"]
                save_token(_normalize_token_for_save(new_token))
                reset_spotify_runtime_clients()
                return new_token
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            is_auth_error = "401" in err_str or "invalid_grant" in err_str or "invalid_client" in err_str
            is_retryable = "timeout" in err_str or "connection" in err_str or "429" in err_str
            if is_auth_error or not is_retryable or attempt >= 2:
                if "invalid_grant" in err_str:
                    logger.warning(
                        "Token refresh invalid_grant; keep token file until explicit disconnect."
                    )
                logger.error(f"Failed to refresh token: {e}")
                return None
            time.sleep(1.0 * (attempt + 1))

    logger.error(f"Failed to refresh token after 3 attempts: {last_error}")
    return None


def get_token_manager() -> TokenManager:
    global _token_manager
    if _token_manager is None:
        with _service_lock:
            if _token_manager is None:
                auth = SpotifyAuth.from_env()
                auth.access_token_cache = TOKEN_FILE_PATH
                _token_manager = TokenManager(auth)
    return _token_manager


def get_api_wrapper() -> SpotifyApiWrapper:
    global _api_wrapper
    if _api_wrapper is not None:
        return _api_wrapper
    tm = get_token_manager()
    with _service_lock:
        if _api_wrapper is None:
            _api_wrapper = SpotifyApiWrapper(tm)
    return _api_wrapper


def get_spotify_client() -> Optional[Spotify]:
    """Spotipy client with shared PKCE OAuth auth_manager (auto-refresh on API calls)."""
    global _spotify_client
    if _spotify_client is not None:
        return _spotify_client

    with _service_lock:
        if _spotify_client is not None:
            return _spotify_client
        try:
            from alarm_playback.token_storage import repair_token_scope_if_missing

            repair_token_scope_if_missing()
            refresh_token_if_needed()
            oauth = get_spotify_oauth()
            if not oauth.validate_token(oauth.cache_handler.get_cached_token()):
                logger.warning("No valid Spotify token; authentication required.")
                return None
            _spotify_client = spotipy.Spotify(auth_manager=oauth)
            if os.path.exists(TOKEN_FILE_PATH):
                try:
                    os.chmod(TOKEN_FILE_PATH, 0o600)
                except OSError:
                    pass
            return _spotify_client
        except Exception as e:
            logger.error(f"Error creating Spotify client: {e}")
            return None


def reset_spotify_runtime_clients() -> None:
    """Drop cached API clients after token refresh or disconnect."""
    global _spotify_client, _api_wrapper
    with _service_lock:
        _spotify_client = None
        if _api_wrapper is not None:
            _api_wrapper._reset_client(invalidate_cache=True)
        if _token_manager is not None:
            _token_manager._spotify = None
            _token_manager._token_info = None


def reset_spotify_all() -> None:
    """Full reset: OAuth singleton, runtime clients, PKCE verifier file."""
    reset_spotify_runtime_clients()
    reset_spotify_oauth_singleton()
    global _token_manager
    with _service_lock:
        _token_manager = None
        _api_wrapper = None


def cloud_devices_for_web() -> List[Dict[str, Any]]:
    """Device list for templates/API (excludes Web-API-restricted devices)."""
    devices = get_api_wrapper().get_devices(force_refresh=False)
    out = []
    for d in devices:
        if d.is_restricted:
            continue
        out.append(
            {
                "id": d.id,
                "name": d.name,
                "type": d.device_type,
                "is_active": d.is_active,
                "is_private_session": d.is_private_session,
                "is_restricted": d.is_restricted,
                "volume_percent": d.volume_percent or 0,
            }
        )
    return out


def playlists_for_web() -> List[Dict[str, Any]]:
    items = get_api_wrapper().get_playlists()
    return [
        {
            "name": p.get("name"),
            "uri": p.get("uri"),
            "id": p.get("id"),
            "tracks": (p.get("tracks") or {}).get("total", 0),
        }
        for p in items
    ]


def find_cloud_device_by_name(name: str) -> Optional[CloudDevice]:
    """Match a device name against non-restricted Spotify Connect devices."""
    if not name:
        return None
    devices = get_api_wrapper().get_devices(force_refresh=True)
    usable = [d for d in devices if not d.is_restricted]
    target = name.lower().strip()
    for device in usable:
        if device.name and device.name.lower().strip() == target:
            return device
    for device in usable:
        if not device.name:
            continue
        dev_lower = device.name.lower().strip()
        if target in dev_lower or dev_lower in target:
            return device
    return None

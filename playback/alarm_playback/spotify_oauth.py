"""
Spotify OAuth: Authorization Code + PKCE for confidential clients (client secret on server).

Spotify requires PKCE for new integrations; token exchange uses Basic auth (client_id:secret)
plus code_verifier. Refresh uses Authorization Code flow (Basic auth), not public PKCE-only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
import threading
import urllib.parse as urllibparse
from typing import Any, Dict, Optional

import requests
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError

from alarm_playback.token_storage import (
    SPOTIFY_AUTHORIZE_SCOPE,
    SPOTIFY_OAUTH_SCOPE,
    TOKEN_FILE_PATH,
    normalize_scope,
    read_token_scope,
    token_file_lock,
)

logger = logging.getLogger(__name__)

OAUTH_PENDING_FILE = TOKEN_FILE_PATH + ".oauth_pending"
_LEGACY_PKCE_FILE = TOKEN_FILE_PATH + ".pkce_verifier"
_oauth_singleton: Optional["SpotifyOAuthPKCE"] = None
_oauth_lock = threading.Lock()


def _write_pending(data: Dict[str, str]) -> None:
    data = dict(data)
    data.setdefault("created_at", str(time.time()))
    os.makedirs(os.path.dirname(OAUTH_PENDING_FILE) or ".", exist_ok=True)
    with token_file_lock:
        tmp = OAUTH_PENDING_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, OAUTH_PENDING_FILE)
        try:
            os.chmod(OAUTH_PENDING_FILE, 0o600)
        except OSError:
            pass


def _read_pending() -> Dict[str, str]:
    with token_file_lock:
        for path in (OAUTH_PENDING_FILE, _LEGACY_PKCE_FILE):
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, dict) else {}
            except Exception:
                continue
    return {}


def clear_oauth_pending() -> None:
    with token_file_lock:
        for path in (OAUTH_PENDING_FILE, _LEGACY_PKCE_FILE):
            try:
                if os.path.isfile(path):
                    os.unlink(path)
            except OSError:
                pass


def validate_oauth_state(state: Optional[str]) -> bool:
    """Verify callback state matches value from authorize step (CSRF protection)."""
    if not state or not str(state).strip():
        return False
    expected = _read_pending().get("state")
    if not expected:
        return False
    return secrets.compare_digest(str(state).strip(), str(expected).strip())


class SpotifyOAuthPKCE(SpotifyOAuth):
    """Authorization Code with PKCE (S256) and client secret for token exchange/refresh."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._code_challenge_method = "S256"
        self.code_verifier: Optional[str] = None
        self.code_challenge: Optional[str] = None

    def _generate_pkce_pair(self) -> None:
        self.code_verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(self.code_verifier.encode("utf-8")).digest()
        self.code_challenge = (
            base64.urlsafe_b64encode(digest).decode("utf-8").replace("=", "")
        )

    def _add_custom_values_to_token_info(self, token_info):
        """Record the scope Spotify granted; spotipy would record the scope we asked for."""
        granted = token_info.get("scope") or read_token_scope()
        token_info = super()._add_custom_values_to_token_info(token_info)
        token_info["scope"] = normalize_scope(granted)
        return token_info

    def get_authorize_url(self, state=None):
        self._generate_pkce_pair()
        oauth_state = state if state is not None else secrets.token_urlsafe(16)
        _write_pending({"code_verifier": self.code_verifier, "state": oauth_state})

        payload: Dict[str, Any] = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "code_challenge_method": self._code_challenge_method,
            "code_challenge": self.code_challenge,
            "state": oauth_state,
        }
        payload["scope"] = SPOTIFY_AUTHORIZE_SCOPE
        if self.show_dialog:
            payload["show_dialog"] = True

        return f"{self.OAUTH_AUTHORIZE_URL}?{urllibparse.urlencode(payload)}"

    def get_access_token(self, code=None, as_dict=True, check_cache=True):
        if check_cache:
            token_info = self.validate_token(self.cache_handler.get_cached_token())
            if token_info is not None:
                if self.is_token_expired(token_info):
                    token_info = self.refresh_access_token(token_info["refresh_token"])
                return token_info if as_dict else token_info["access_token"]

        pending = _read_pending()
        code_verifier = pending.get("code_verifier")
        if not code_verifier:
            raise SpotifyOauthError(
                "Missing PKCE code_verifier. Start login from / (Connect Spotify) and complete "
                "the redirect without restarting the container between authorize and callback."
            )

        payload = {
            "redirect_uri": self.redirect_uri,
            "code": code or self.get_auth_response(),
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        }

        headers = {
            **self._make_authorization_headers(),
            "Content-Type": "application/x-www-form-urlencoded",
        }

        try:
            response = self._session.post(
                self.OAUTH_TOKEN_URL,
                data=payload,
                headers=headers,
                verify=True,
                proxies=self.proxies,
                timeout=self.requests_timeout,
            )
            response.raise_for_status()
            token_info = response.json()
            token_info = self._add_custom_values_to_token_info(token_info)
            self.cache_handler.save_token_to_cache(token_info)
            clear_oauth_pending()
            return token_info if as_dict else token_info["access_token"]
        except requests.exceptions.HTTPError as http_error:
            self._handle_oauth_error(http_error)


def create_spotify_oauth() -> SpotifyOAuthPKCE:
    """Build OAuth manager from environment (shared cache_path)."""
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", "https://localhost/callback")
    if not all([client_id, client_secret, redirect_uri]):
        raise SpotifyOauthError(
            "SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, and SPOTIFY_REDIRECT_URI are required"
        )
    os.makedirs(os.path.dirname(TOKEN_FILE_PATH) or ".", exist_ok=True)
    return SpotifyOAuthPKCE(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=SPOTIFY_OAUTH_SCOPE,
        cache_path=TOKEN_FILE_PATH,
        open_browser=False,
        show_dialog=False,
        requests_timeout=15,
    )


def get_spotify_oauth() -> SpotifyOAuthPKCE:
    """Process-wide Spotify OAuth manager (PKCE authorize + secret-backed token exchange)."""
    global _oauth_singleton
    if _oauth_singleton is None:
        with _oauth_lock:
            if _oauth_singleton is None:
                _oauth_singleton = create_spotify_oauth()
    return _oauth_singleton


def reset_spotify_oauth_singleton() -> None:
    """Clear cached OAuth manager (after disconnect or credential change)."""
    global _oauth_singleton
    with _oauth_lock:
        _oauth_singleton = None
    clear_oauth_pending()

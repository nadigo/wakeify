"""
Shared token file storage utilities for Spotify OAuth.

Provides a process-wide lock for token file operations so spotify_client and
TokenManager (spotify_api) can safely read/write the same token.json without races.
"""

import json
import logging
import os
import threading
from typing import Optional

logger = logging.getLogger(__name__)

BASE_DIR = os.getenv("BASE_DIR", "/data/wakeify")
TOKEN_FILE_PATH = os.path.join(BASE_DIR, "data", "token.json")

# Canonical OAuth scopes (see spotify_oauth / spotify_service). Spotipy validate_token() returns None
# if "scope" is missing from the cache file, then falls through to interactive OAuth → EOFError in Docker.
SPOTIFY_OAUTH_SCOPE = (
    "user-read-playback-state user-modify-playback-state "
    "user-read-currently-playing playlist-read-private playlist-read-collaborative"
)

# Needed to sign a speaker in to Spotify (Zeroconf addUser). Requested at login but not
# required, so logins made before it was added keep working until the user reconnects.
SPEAKER_LOGIN_SCOPE = "streaming"
SPOTIFY_AUTHORIZE_SCOPE = f"{SPOTIFY_OAUTH_SCOPE} {SPEAKER_LOGIN_SCOPE}"

# Process-wide lock for token file read/write (prevents races between background
# refresh, health check, and playback token operations)
token_file_lock = threading.Lock()


def normalize_scope(scope: Optional[str]) -> str:
    """Canonical scopes first, then any other scope the token was actually granted."""
    required = SPOTIFY_OAUTH_SCOPE.split()
    extras = sorted(set((scope or "").split()) - set(required))
    return " ".join(required + extras)


def read_token_scope() -> Optional[str]:
    """Scope recorded in token.json, or None if there is no readable token."""
    with token_file_lock:
        try:
            with open(TOKEN_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("scope") if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None


def can_sign_in_speakers() -> bool:
    """True if the saved login was granted the scope speakers require."""
    return SPEAKER_LOGIN_SCOPE in (read_token_scope() or "").split()


def repair_token_scope_if_missing() -> bool:
    """
    Ensure token.json has canonical scope. Spotipy treats missing/inconsistent scope
    as invalid cache and can fall through to stdin OAuth (blocked in containers → EOFError).
    """
    if not os.path.isfile(TOKEN_FILE_PATH):
        return False
    with token_file_lock:
        try:
            with open(TOKEN_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return False
            scope_val = data.get("scope")
            normalized = normalize_scope(scope_val)
            if scope_val is not None and str(scope_val).strip() == normalized:
                return False
            data["scope"] = normalized
            tmp_path = TOKEN_FILE_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, TOKEN_FILE_PATH)
            try:
                os.chmod(TOKEN_FILE_PATH, 0o600)
            except OSError:
                pass
            logger.warning(
                "Repaired token.json scope to canonical OAuth scope "
                "(avoids Spotipy cache rejection / EOFError fallthrough)"
            )
            return True
        except Exception as exc:
            logger.debug("Token scope repair skipped: %s", exc)
            return False

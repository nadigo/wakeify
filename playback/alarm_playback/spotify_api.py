"""Spotify Web API wrapper using spotipy."""

import json
import logging
import os
import random
import shutil
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from spotipy import Spotify, SpotifyException
from alarm_playback.spotify_oauth import get_spotify_oauth
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from alarm_playback.config import SpotifyAuth
from alarm_playback.models import CloudDevice
from alarm_playback.token_storage import TOKEN_FILE_PATH, normalize_scope, token_file_lock

logger = logging.getLogger(__name__)


def _normalize_token_for_save(token_info: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure token has expires_at and scope (Spotipy cache validation requires scope)."""
    out = dict(token_info)
    if not out.get("expires_at") and out.get("expires_in") is not None:
        out["expires_at"] = time.time() + int(out["expires_in"])
    # Keep a canonical scope string in cache so all app components validate consistently.
    out["scope"] = normalize_scope(out.get("scope"))
    return out


class TokenManager:
    """Manages Spotify access token with automatic refresh."""

    def __init__(self, auth_config: SpotifyAuth):
        self.auth_config = auth_config
        self._spotify = None
        self._oauth = None
        self._token_info: Optional[Dict[str, Any]] = None
        self._token_lock = threading.Lock()
        self._last_refresh_ts: float = 0.0
        self._refresh_margin_s = 300.0  # Refresh 5 min before expiry (access tokens ~1h)

    def _create_oauth_manager(self):
        """Shared PKCE OAuth manager (same instance as web UI / spotify_service)."""
        if self._oauth is None:
            self._oauth = get_spotify_oauth()
        return self._oauth

    def _oauth_cache_path(self) -> str:
        """Return a stable cache path; never allow Spotipy to fall back to `.cache`."""
        raw_path = (self.auth_config.access_token_cache or "").strip()
        return raw_path or TOKEN_FILE_PATH

    def _token_file_path(self) -> Path:
        """Use same path as OAuth cache_path for consistency."""
        path = Path(self._oauth_cache_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _handle_invalid_grant(self, err_msg: str) -> None:
        """On invalid_grant, clear in-memory auth state but keep token file for explicit disconnect flow."""
        self._token_info = None
        self._spotify = None
        logger.warning(
            "Spotify OAuth returned invalid_grant; keeping token file unchanged. "
            "Use explicit disconnect to clear credentials before reconnecting."
        )

    def _save_token_to_file(self, token_info: Dict[str, Any]) -> None:
        """Save token atomically with backup; use shared lock for coordination with spotify_client."""
        with token_file_lock:
            try:
                token_info = _normalize_token_for_save(token_info)
                token_file = self._token_file_path()
                tmp_path = token_file.with_suffix(".tmp")
                tmp_path.write_text(json.dumps(token_info, indent=2))
                if token_file.exists():
                    try:
                        shutil.copy2(str(token_file), str(token_file) + ".bak")
                    except OSError:
                        pass
                tmp_path.replace(token_file)
                try:
                    os.chmod(str(token_file), 0o600)
                except OSError:
                    pass
            except Exception as exc:
                logger.debug(f"Failed to persist Spotify token to file: {exc}")

    def _ensure_token_info(self, force_refresh: bool = False) -> Tuple[Dict[str, Any], bool]:
        """Ensure we have a non-expired token_info payload."""
        with self._token_lock:
            refreshed = False
            oauth = self._create_oauth_manager()

            if force_refresh or not self._token_info:
                token_info = oauth.get_cached_token()
                if not token_info:
                    token_info = self._load_token_from_file()

                    if not token_info and self.auth_config.refresh_token:
                        try:
                            token_info = oauth.refresh_access_token(self.auth_config.refresh_token)
                            refreshed = True
                            logger.info("Successfully refreshed Spotify token from environment refresh token")
                        except Exception as exc:
                            if "invalid_grant" in str(exc).lower():
                                self._handle_invalid_grant(str(exc))
                            logger.error(f"Failed to refresh Spotify token from environment: {exc}")
                            raise
                    elif not token_info:
                        raise ValueError("No Spotify token available in cache, file, or environment refresh token")

                if token_info:
                    token_info = dict(token_info)
                    self._synchronize_refresh_token(token_info)

                    if refreshed and token_info:
                        self._save_token_to_file(token_info)
                    self._token_info = token_info

            if not self._token_info:
                raise ValueError("Spotify token info unavailable after initialization")

            expires_at = self._token_info.get("expires_at")
            now = time.time()
            if not expires_at or expires_at - now <= self._refresh_margin_s:
                refresh_token = self._token_info.get("refresh_token") or self.auth_config.refresh_token
                if not refresh_token:
                    logger.error("Spotify token about to expire but no refresh_token is available")
                else:
                    try:
                        token_info = oauth.refresh_access_token(refresh_token)
                        refreshed = True
                        if token_info:
                            token_info = dict(token_info)
                            self._synchronize_refresh_token(token_info)
                            self._token_info = token_info
                            self._save_token_to_file(token_info)
                        else:
                            logger.error("Spotify OAuth returned empty token payload during refresh")
                            raise ValueError("Empty token payload on refresh")
                        logger.debug("Spotify token refreshed due to expiry window")
                    except Exception as exc:
                        if "invalid_grant" in str(exc).lower():
                            self._handle_invalid_grant(str(exc))
                        logger.error(f"Failed to refresh Spotify token using refresh token: {exc}")
                        raise

            if refreshed:
                self._spotify = None
                self._last_refresh_ts = time.time()

            return self._token_info, refreshed

    def _synchronize_refresh_token(self, token_info: Dict[str, Any]) -> None:
        """Ensure refresh token stays in sync between config, memory, and cache."""
        refresh_token = token_info.get("refresh_token")
        if refresh_token:
            self.auth_config.refresh_token = refresh_token
        elif self.auth_config.refresh_token:
            token_info["refresh_token"] = self.auth_config.refresh_token

    def _create_spotify_client(self) -> Spotify:
        """Create authenticated Spotify client."""
        if self._spotify is None:
            token_info, _ = self._ensure_token_info()
            self._spotify = Spotify(auth=token_info["access_token"])
        return self._spotify

    def _load_token_from_file(self) -> Optional[Dict[str, Any]]:
        """Load token from existing token.json file (uses shared lock for coordination)."""
        def _parse() -> Optional[Dict[str, Any]]:
            token_file = self._token_file_path()
            if not token_file.exists():
                return None
            token_data = json.loads(token_file.read_text())
            if not isinstance(token_data, dict):
                return None
            if token_data.get("expires_at", 0) > time.time():
                return token_data
            if "refresh_token" in token_data:
                return token_data
            return None

        with token_file_lock:
            try:
                return _parse()
            except json.JSONDecodeError:
                time.sleep(0.5)
                try:
                    return _parse()
                except Exception as e:
                    logger.error(f"Failed to load token from file: {e}")
                    return None
            except Exception as e:
                logger.error(f"Failed to load token from file: {e}")
                return None

    def get_access_token(self) -> str:
        """Get valid access token, refreshing if necessary."""
        try:
            token_info, _ = self._ensure_token_info()
            access_token = token_info.get("access_token")
            if not access_token:
                raise ValueError("Spotify token payload missing access_token")
            return access_token
        except Exception as e:
            logger.error(f"Failed to get access token: {e}")
            raise

    def refresh_token_if_needed(self, force: bool = False) -> bool:
        """Refresh token if it's expired or close to expiring."""
        try:
            _, refreshed = self._ensure_token_info(force_refresh=force)
            if refreshed:
                logger.info("Spotify access token refreshed")
            return refreshed
        except Exception as e:
            logger.error(f"Token refresh failed: {e}")
            return False


class SpotifyApiWrapper:
    """Wrapper around spotipy for alarm playback operations."""

    DEVICE_CACHE_TTL_S = 0.75
    TOKEN_VALIDATION_TTL_S = 300.0
    PLAYLIST_CACHE_TTL_S = 300.0
    PLAYLIST_CACHE_MAX_ENTRIES = 64
    REQUEST_TIMEOUT_S = 8.0

    def __init__(self, token_manager: TokenManager):
        self.token_manager = token_manager
        self._spotify = None
        self._client_token: Optional[str] = None
        self._client_lock = threading.RLock()
        self._device_cache: Optional[Tuple[List[CloudDevice], float]] = None
        self._last_validation_ts: float = 0.0
        self._playlist_track_cache: "OrderedDict[str, Tuple[int, float]]" = OrderedDict()

    def _get_client(self) -> Spotify:
        """Get authenticated Spotify client."""
        with self._client_lock:
            access_token = self.token_manager.get_access_token()
            if self._spotify is not None and self._client_token == access_token:
                return self._spotify

            client = Spotify(auth=access_token, requests_timeout=self.REQUEST_TIMEOUT_S)
            if not hasattr(client, "_auth_manager") or client._auth_manager is None:
                from spotipy.oauth2 import SpotifyClientCredentials

                auth_manager = SpotifyClientCredentials(
                    client_id=self.token_manager.auth_config.client_id,
                    client_secret=self.token_manager.auth_config.client_secret,
                )
                auth_manager.get_access_token = lambda: access_token  # type: ignore[assignment]
                client._auth_manager = auth_manager  # type: ignore[attr-defined]

            self._spotify = client
            self._client_token = access_token
            self._last_validation_ts = 0.0
        return self._spotify

    def speaker_login_creds(self) -> Dict[str, str]:
        """Credentials for signing a speaker in to this Spotify account (Zeroconf addUser)."""
        return {
            "userName": self._get_client().current_user()["id"],
            "accessToken": self.token_manager.get_access_token(),
        }

    def _reset_client(self, invalidate_cache: bool = False) -> None:
        """Drop cached Spotify client safely."""
        with self._client_lock:
            self._spotify = None
            self._client_token = None
        if invalidate_cache:
            self.invalidate_device_cache()
        self._last_validation_ts = 0.0

    def invalidate_device_cache(self) -> None:
        """Clear cached Spotify device list."""
        self._device_cache = None

    def _get_cached_playlist_tracks(self, playlist_id: str) -> Optional[int]:
        """Return cached playlist track count if still fresh."""
        self._purge_expired_playlist_entries()
        cached = self._playlist_track_cache.get(playlist_id)
        if not cached:
            return None
        count, cached_ts = cached
        if time.time() - cached_ts <= self.PLAYLIST_CACHE_TTL_S:
            return count
        self._playlist_track_cache.pop(playlist_id, None)
        return None

    def _set_cached_playlist_tracks(self, playlist_id: str, track_count: int) -> None:
        """Store playlist track count in cache."""
        if track_count < 0:
            return
        now = time.time()
        if playlist_id in self._playlist_track_cache:
            self._playlist_track_cache.move_to_end(playlist_id)
        self._playlist_track_cache[playlist_id] = (track_count, now)
        while len(self._playlist_track_cache) > self.PLAYLIST_CACHE_MAX_ENTRIES:
            self._playlist_track_cache.popitem(last=False)

    def _purge_expired_playlist_entries(self) -> None:
        """Remove expired playlist cache entries."""
        if not self._playlist_track_cache:
            return
        now = time.time()
        expired_keys = [
            playlist_id
            for playlist_id, (_, ts) in self._playlist_track_cache.items()
            if now - ts > self.PLAYLIST_CACHE_TTL_S
        ]
        for playlist_id in expired_keys:
            self._playlist_track_cache.pop(playlist_id, None)

    def _extract_playlist_id(self, context_uri: str) -> Optional[str]:
        """Extract playlist ID from a Spotify context URI."""
        if not context_uri:
            return None
        if context_uri.startswith("spotify:playlist:"):
            return context_uri.split(":")[-1]
        if context_uri.startswith("https://open.spotify.com/playlist/"):
            return context_uri.rstrip("/").split("/")[-1].split("?")[0]
        return None

    def _get_playlist_track_count(self, client: Spotify, context_uri: str) -> Optional[int]:
        """Retrieve total number of tracks for the playlist backing the given context."""
        playlist_id = self._extract_playlist_id(context_uri)
        if not playlist_id:
            return None

        cached_total = self._get_cached_playlist_tracks(playlist_id)
        if cached_total is not None:
            return cached_total

        playlist_info = None
        for fields in ("items.total", "tracks.total"):
            try:
                playlist_info = client.playlist(playlist_id, fields=fields)
                if playlist_info:
                    break
            except Exception as exc:
                logger.debug(f"Failed playlist metadata {playlist_id} fields={fields}: {exc}")
        if not playlist_info:
            return None

        total_tracks = (
            playlist_info.get("items", {}).get("total")
            or playlist_info.get("tracks", {}).get("total")
            or 0
        )
        if isinstance(total_tracks, int) and total_tracks >= 0:
            self._set_cached_playlist_tracks(playlist_id, total_tracks)
            return total_tracks
        return None

    def _validate_token_if_needed(self, client: Spotify) -> None:
        """Call a lightweight validation endpoint only when stale."""
        now = time.time()
        if now - self._last_validation_ts < self.TOKEN_VALIDATION_TTL_S:
            return

        try:
            user_info = client.current_user()
            user_id = user_info.get("id", "unknown") if user_info else "unknown"
            user_display_name = user_info.get("display_name", "unknown") if user_info else "unknown"
            logger.debug(f"Token validated: user_id={user_id}, display_name={user_display_name}")
        except Exception as exc:
            logger.warning(f"Failed to validate Spotify token via current_user(): {exc}")
        finally:
            self._last_validation_ts = now

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((SpotifyException,)),
    )
    def get_devices(self, force_refresh: bool = False) -> List[CloudDevice]:
        """Get list of available Spotify devices."""
        try:
            now = time.time()
            if not force_refresh and self._device_cache:
                cached_devices, cached_ts = self._device_cache
                if now - cached_ts <= self.DEVICE_CACHE_TTL_S:
                    logger.debug("Returning cached Spotify device list")
                    return cached_devices

            self.token_manager.refresh_token_if_needed()
            client = self._get_client()
            self._validate_token_if_needed(client)
            devices_response = client.devices()
            devices = devices_response.get("devices", [])

            if not devices:
                logger.debug("Spotify API returned empty device list")
            else:
                device_names = [d.get("name", "unknown") for d in devices]
                logger.debug(f"Spotify API returned {len(devices)} devices: {device_names}")

            cloud_devices = [
                CloudDevice.from_spotify_dict(device_dict) for device_dict in devices
            ]
            restricted = [d.name for d in cloud_devices if d.is_restricted]
            if restricted:
                logger.debug(
                    "Skipping %d restricted device(s) for Web API control: %s",
                    len(restricted),
                    restricted,
                )
            cloud_devices = [d for d in cloud_devices if d.is_controllable_via_web_api()]

            logger.debug(f"Retrieved {len(cloud_devices)} controllable devices from Spotify API")
            self._device_cache = (cloud_devices, time.time())
            return cloud_devices

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed(force=True)
                self._reset_client(invalidate_cache=True)
                raise
            logger.error(f"Spotify API error getting devices: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error getting devices: {e}")
            raise

    @staticmethod
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((SpotifyException,)),
    )
    def _fetch_all_current_user_playlists(client: Spotify, page_limit: int = 50) -> List[Dict[str, Any]]:
        """Paginate through GET /me/playlists."""
        items: List[Dict[str, Any]] = []
        offset = 0
        while True:
            page = client.current_user_playlists(limit=page_limit, offset=offset)
            if not page:
                break
            batch = page.get("items") or []
            items.extend(batch)
            if not page.get("next") or len(batch) < page_limit:
                break
            offset += page_limit
        return items

    def get_playlists(self) -> List[Dict[str, Any]]:
        """Get all of the user's playlists (paginated)."""
        try:
            client = self._get_client()
            return SpotifyApiWrapper._fetch_all_current_user_playlists(client)

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed()
                self._reset_client()
                raise
            logger.error(f"Spotify API error getting playlists: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error getting playlists: {e}")
            raise

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((SpotifyException,)),
    )
    def put_transfer(self, device_id: str, play: bool = False) -> None:
        """Transfer playback to a specific device."""
        try:
            self.token_manager.refresh_token_if_needed()
            client = self._get_client()
            client.transfer_playback(device_id=device_id, force_play=play)
            logger.debug(f"Transferred playback to device {device_id} (play={play})")
            self.invalidate_device_cache()

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed(force=True)
                self._reset_client(invalidate_cache=True)
                raise
            logger.error(f"Spotify API error transferring playback: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error transferring playback: {e}")
            raise

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((SpotifyException,)),
    )
    def put_volume(self, device_id: str, percent: int) -> None:
        """Set volume for a specific device."""
        try:
            self.token_manager.refresh_token_if_needed()
            client = self._get_client()
            client.volume(volume_percent=percent, device_id=device_id)
            logger.debug(f"Set volume to {percent}% for device {device_id}")

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed(force=True)
                self._reset_client()
                raise
            logger.error(f"Spotify API error setting volume: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error setting volume: {e}")
            raise

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((SpotifyException,)),
    )
    def put_play(
        self,
        device_id: str,
        context_uri: Optional[str] = None,
        retry_404_delay_s: float = 0.7,
        shuffle: bool = False,
    ) -> None:
        """Start playback on a specific device."""
        try:
            self.token_manager.refresh_token_if_needed()
            client = self._get_client()

            if shuffle:
                try:
                    client.shuffle(True, device_id=device_id)
                    logger.debug(f"Shuffle enabled on device {device_id}")
                except Exception as e:
                    logger.warning(f"Failed to set shuffle on device {device_id}: {e}")

            if context_uri:
                if shuffle and "playlist" in context_uri:
                    try:
                        total_tracks = self._get_playlist_track_count(client, context_uri)

                        if total_tracks and total_tracks > 1:
                            random_offset = random.randint(0, total_tracks - 1)
                            logger.debug(f"Starting shuffled playlist at random position {random_offset} of {total_tracks}")
                            client.start_playback(device_id=device_id, context_uri=context_uri, offset={"position": random_offset})
                        else:
                            client.start_playback(device_id=device_id, context_uri=context_uri)
                            logger.info(f"Started playback on device {device_id} with context {context_uri}")
                    except Exception as e:
                        logger.warning(f"Could not get playlist info for random offset: {e}")
                        client.start_playback(device_id=device_id, context_uri=context_uri)
                        logger.info(f"Started playback on device {device_id} with context {context_uri}")
                else:
                    client.start_playback(device_id=device_id, context_uri=context_uri)
                    logger.info(f"Started playback on device {device_id} with context {context_uri}")
            else:
                client.start_playback(device_id=device_id)
                logger.info(f"Started playback on device {device_id}")

            self.invalidate_device_cache()

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed()
                self._reset_client(invalidate_cache=True)
                raise
            elif e.http_status == 403:
                logger.error(
                    "Spotify returned 403 for playback — Premium may be required or device "
                    "does not allow remote control."
                )
                raise
            elif e.http_status == 404:
                logger.warning(f"Device {device_id} not found (404), retrying after {retry_404_delay_s}s...")
                time.sleep(retry_404_delay_s)

                try:
                    if shuffle:
                        try:
                            client.shuffle(True, device_id=device_id)
                            logger.info(f"Shuffle enabled on device {device_id} (retry)")
                        except Exception:
                            pass

                    if context_uri:
                        if shuffle and "playlist" in context_uri:
                            try:
                                total_tracks = self._get_playlist_track_count(client, context_uri)

                                if total_tracks and total_tracks > 1:
                                    random_offset = random.randint(0, total_tracks - 1)
                                    logger.info(f"Starting shuffled playlist at random position {random_offset} of {total_tracks} (retry)")
                                    client.start_playback(device_id=device_id, context_uri=context_uri, offset={"position": random_offset})
                                else:
                                    client.start_playback(device_id=device_id, context_uri=context_uri)
                            except Exception:
                                client.start_playback(device_id=device_id, context_uri=context_uri)
                        else:
                            client.start_playback(device_id=device_id, context_uri=context_uri)
                    else:
                        client.start_playback(device_id=device_id)
                    logger.info(f"Retry successful - started playback on device {device_id}")
                    self.invalidate_device_cache()
                except SpotifyException as retry_e:
                    logger.error(f"Retry failed for device {device_id}: {retry_e}")
                    raise retry_e
            else:
                logger.error(f"Spotify API error starting playback: {e}")
                raise
        except Exception as e:
            logger.error(f"Unexpected error starting playback: {e}")
            raise

    def get_current_playback(self) -> Optional[Dict[str, Any]]:
        """Get current playback state."""
        try:
            self.token_manager.refresh_token_if_needed()
            client = self._get_client()
            return client.current_playback()

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed(force=True)
                self._reset_client()
                raise
            logger.error(f"Spotify API error getting current playback: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error getting current playback: {e}")
            raise

    def pause_playback(self, device_id: str) -> None:
        """Pause playback on a specific device."""
        try:
            self.token_manager.refresh_token_if_needed()
            client = self._get_client()
            client.pause_playback(device_id=device_id)
            logger.info(f"Paused playback on device {device_id}")
            self.invalidate_device_cache()

        except SpotifyException as e:
            if e.http_status == 401:
                logger.warning("Access token expired, refreshing...")
                self.token_manager.refresh_token_if_needed(force=True)
                self._reset_client(invalidate_cache=True)
                raise
            logger.error(f"Spotify API error pausing playback: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error pausing playback: {e}")
            raise

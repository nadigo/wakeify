"""
Spotify bridge for Wakeify — delegates to unified alarm_playback.spotify_service.
"""

from alarm_playback.spotify_service import (
    REFRESH_MARGIN_S,
    cloud_devices_for_web,
    find_cloud_device_by_name,
    get_api_wrapper,
    get_spotify_client,
    load_token,
    playlists_for_web,
    refresh_token_if_needed,
    reset_spotify_all,
    reset_spotify_runtime_clients,
    save_token,
)
from alarm_playback.token_storage import TOKEN_FILE_PATH as TOKEN_FILE

from alarm_config import AlarmSystemConfig

# Backward-compatible aliases
load_token_simple = load_token
save_token_simple = save_token
refresh_token_simple = refresh_token_if_needed


class AlarmSpotifyClient:
    """Thin wrapper around shared SpotifyApiWrapper for tests and health checks."""

    def __init__(self, config: AlarmSystemConfig):
        self.config = config
        self._api_wrapper = None
        self._device_cache = {"devices": [], "timestamp": 0, "ttl": 30}

    @property
    def api_wrapper(self):
        if self._api_wrapper is None:
            self._api_wrapper = get_api_wrapper()
        return self._api_wrapper

    def get_devices(self, use_cache: bool = True):
        import time

        current_time = time.time()
        if (
            use_cache
            and self._device_cache["timestamp"] + self._device_cache["ttl"] > current_time
        ):
            return self._device_cache["devices"]

        devices = cloud_devices_for_web()
        self._device_cache = {
            "devices": devices,
            "timestamp": current_time,
            "ttl": 30,
        }
        return devices

    def get_playlists(self):
        return playlists_for_web()

    def get_device_by_name(self, device_name: str):
        cloud = find_cloud_device_by_name(device_name)
        if not cloud:
            return None
        return {
            "id": cloud.id,
            "name": cloud.name,
            "type": cloud.device_type,
            "is_active": cloud.is_active,
            "is_private_session": cloud.is_private_session,
            "is_restricted": cloud.is_restricted,
            "volume_percent": cloud.volume_percent or 0,
        }

    def transfer_playback(self, device_id: str, play: bool = False) -> bool:
        try:
            self.api_wrapper.put_transfer(device_id=device_id, play=play)
            return True
        except Exception:
            return False

    def set_volume(self, device_id: str, volume_percent: int) -> bool:
        try:
            self.api_wrapper.put_volume(device_id=device_id, percent=volume_percent)
            return True
        except Exception:
            return False

    def start_playback(self, device_id: str, context_uri: str, retry_404_delay_s: float = 0.7) -> bool:
        try:
            self.api_wrapper.put_play(
                device_id=device_id,
                context_uri=context_uri,
                retry_404_delay_s=retry_404_delay_s,
            )
            return True
        except Exception:
            return False

    def pause_playback(self, device_id: str) -> bool:
        try:
            self.api_wrapper.pause_playback(device_id=device_id)
            return True
        except Exception:
            return False

    def get_current_playback(self):
        try:
            return self.api_wrapper.get_current_playback()
        except Exception:
            return None

    def is_device_online(self, device_name: str) -> bool:
        device = self.get_device_by_name(device_name)
        return bool(device and device.get("is_active"))

    def wait_for_device(self, device_name: str, timeout_s: float = 20.0):
        import time

        start = time.time()
        while time.time() - start < timeout_s:
            device = self.get_device_by_name(device_name)
            if device:
                return device
            time.sleep(0.5)
        return None

    def get_device_health(self, device_name: str):
        device = self.get_device_by_name(device_name)
        if not device:
            return {
                "found": False,
                "online": False,
                "error": "Device not found in Spotify API",
            }
        return {
            "found": True,
            "online": device.get("is_active", False),
            "device_id": device.get("id"),
            "name": device.get("name"),
            "volume_percent": device.get("volume_percent"),
            "device_type": device.get("type"),
            "is_private_session": device.get("is_private_session"),
            "is_restricted": device.get("is_restricted"),
        }

    def invalidate_cache(self) -> None:
        self._device_cache["timestamp"] = 0
        self.api_wrapper.invalidate_device_cache()

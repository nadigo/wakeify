"""
Spotify API client bridge between existing token management and playback module
"""

import json
import logging
import os
import shutil
import time
from typing import List, Optional, Dict, Any

# Import playback module components
from alarm_playback.spotify_api import SpotifyApiWrapper, TokenManager
from alarm_playback.models import CloudDevice
from alarm_playback.token_storage import (
    TOKEN_FILE_PATH as TOKEN_FILE,
    SPOTIFY_OAUTH_SCOPE,
    token_file_lock,
)

from alarm_config import AlarmSystemConfig

logger = logging.getLogger(__name__)

# Refresh token 5 min before expiry (access tokens last ~1h); keeps token stable
REFRESH_MARGIN_S = 300


def _normalize_token_for_save(token: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure token has expires_at and scope (Spotipy rejects cache without scope)."""
    token = dict(token)
    if not token.get("expires_at") and token.get("expires_in") is not None:
        token["expires_at"] = time.time() + int(token["expires_in"])
    # Keep a canonical scope string in cache so all app components validate consistently.
    token["scope"] = SPOTIFY_OAUTH_SCOPE
    return token


def load_token_simple() -> Optional[Dict[str, Any]]:
    """Load token from file."""
    with token_file_lock:
        try:
            if os.path.exists(TOKEN_FILE):
                with open(TOKEN_FILE, 'r') as f:
                    return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load token: {e}")
        return None


def refresh_token_simple(token: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Refresh access token using refresh token"""
    if not token or 'refresh_token' not in token:
        return None
    
    # Check if token needs refresh (5 min before expiry)
    if time.time() <= token.get("expires_at", 0) - REFRESH_MARGIN_S:
        # Spotipy validate_token() needs scope in the cache file; persist if still missing
        if not token.get("scope") or not str(token.get("scope", "")).strip():
            save_token_simple(token)
        return token
    
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    client_id = os.getenv('SPOTIFY_CLIENT_ID')
    client_secret = os.getenv('SPOTIFY_CLIENT_SECRET')
    redirect_uri = os.getenv('SPOTIFY_REDIRECT_URI')

    if not all([client_id, client_secret, redirect_uri]):
        logger.error("Missing Spotify credentials in environment variables")
        return None

    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    sp_oauth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=SPOTIFY_OAUTH_SCOPE,
        cache_path=TOKEN_FILE,
        open_browser=False,
        show_dialog=False,
    )

    last_error = None
    for attempt in range(3):
        try:
            new_token = sp_oauth.refresh_access_token(token['refresh_token'])
            if new_token:
                # Spotify often omits refresh_token on refresh; preserve it for long-term stability
                if 'refresh_token' not in new_token:
                    new_token['refresh_token'] = token['refresh_token']
                # Preserve scope — refresh responses often omit it; missing scope breaks Spotipy validate_token
                if not new_token.get('scope') or not str(new_token.get('scope', '')).strip():
                    if token.get('scope'):
                        new_token['scope'] = token['scope']
                # Spotify API returns expires_in; ensure expires_at + scope for robust refresh logic
                save_token_simple(_normalize_token_for_save(new_token))
                return new_token
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            is_auth_error = "401" in err_str or "invalid_grant" in err_str or "invalid_client" in err_str
            is_retryable = "timeout" in err_str or "connection" in err_str or "429" in err_str
            if is_auth_error or not is_retryable or attempt >= 2:
                if "invalid_grant" in err_str:
                    logger.warning(
                        "Token refresh returned invalid_grant; keeping token file unchanged. "
                        "Use explicit disconnect to clear credentials before reconnecting."
                    )
                logger.error(f"Failed to refresh token: {e}")
                return None
            time.sleep(1.0 * (attempt + 1))

    logger.error(f"Failed to refresh token after 3 attempts: {last_error}")
    return None

def save_token_simple(token: Dict[str, Any]) -> None:
    """Save token to file atomically to avoid corruption from concurrent writes."""
    with token_file_lock:
        try:
            token = _normalize_token_for_save(token)
            tmp_path = TOKEN_FILE + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(token, f, indent=2)
            # Backup current token before overwrite (recovery from corruption)
            if os.path.exists(TOKEN_FILE):
                try:
                    shutil.copy2(TOKEN_FILE, TOKEN_FILE + ".bak")
                except OSError:
                    pass
            os.replace(tmp_path, TOKEN_FILE)
            try:
                os.chmod(TOKEN_FILE, 0o600)
            except OSError:
                pass
        except Exception as e:
            logger.error(f"Failed to save token: {e}")


class AlarmSpotifyClient:
    """Bridge between existing token management and playback module Spotify API"""
    
    def __init__(self, config: AlarmSystemConfig):
        self.config = config
        self.token_manager = TokenManager(config.spotify)
        self.api_wrapper = SpotifyApiWrapper(self.token_manager)
        self._device_cache = {"devices": [], "timestamp": 0, "ttl": 30}
    
    def get_devices(self, use_cache: bool = True) -> List[Dict[str, Any]]:
        """
        Get available Spotify devices using legacy API for web interface
        
        Args:
            use_cache: Whether to use cached results if available
            
        Returns:
            List of device dictionaries for web interface
        """
        current_time = time.time()
        
        # Check cache validity
        if (use_cache and 
            self._device_cache["timestamp"] + self._device_cache["ttl"] > current_time):
            logger.debug("Using cached device list")
            return self._device_cache["devices"]
        
        try:
            # Use simple token system for web interface compatibility
            token = load_token_simple()
            if not token:
                logger.warning("No token available for devices")
                return []
            
            token = refresh_token_simple(token)
            if not token:
                logger.warning("Token refresh failed for devices")
                return []
            
            # Use spotipy directly for devices
            import spotipy
            sp = spotipy.Spotify(auth=token['access_token'])
            devices_data = sp.devices()
            
            # Convert to simple dictionaries for web interface
            devices = []
            for device_data in devices_data.get('devices', []):
                device_dict = {
                    'id': device_data['id'],
                    'name': device_data['name'],
                    'type': device_data['type'],
                    'is_active': device_data['is_active'],
                    'is_private_session': device_data.get('is_private_session', False),
                    'is_restricted': device_data.get('is_restricted', False),
                    'volume_percent': device_data.get('volume_percent', 0)
                }
                devices.append(device_dict)
            
            # Update cache
            self._device_cache = {
                "devices": devices,
                "timestamp": current_time,
                "ttl": 30
            }
            
            logger.info(f"Retrieved {len(devices)} devices from Spotify API")
            return devices
            
        except Exception as e:
            logger.error(f"Failed to get devices: {e}")
            return []
    
    def get_playlists(self) -> List[Dict[str, Any]]:
        """
        Get user's Spotify playlists using legacy API for web interface
        
        Returns:
            List of playlist dictionaries
        """
        try:
            # Use simple token system for web interface compatibility
            token = load_token_simple()
            if not token:
                logger.warning("No token available for playlists")
                return []
            
            token = refresh_token_simple(token)
            if not token:
                logger.warning("Token refresh failed for playlists")
                return []
            
            # Use spotipy directly for playlists
            import spotipy
            sp = spotipy.Spotify(auth=token['access_token'])
            playlists = sp.current_user_playlists(limit=50)
            
            # Convert to the format expected by the template
            playlist_items = []
            if playlists and 'items' in playlists:
                for playlist in playlists['items']:
                    playlist_items.append({
                        'name': playlist['name'],
                        'uri': playlist['uri'],
                        'id': playlist['id'],
                        'tracks': playlist.get('tracks', {}).get('total', 0)
                    })
            
            logger.info(f"Retrieved {len(playlist_items)} playlists from Spotify API")
            return playlist_items
            
        except Exception as e:
            logger.error(f"Failed to get playlists: {e}")
            return []
    
    def get_device_by_name(self, device_name: str) -> Optional[Dict[str, Any]]:
        """Get device by name"""
        devices = self.get_devices()
        
        # Try exact match first
        for device in devices:
            if device['name'] == device_name:
                return device
        
        # Try case-insensitive match
        for device in devices:
            if device['name'].lower() == device_name.lower():
                return device
        
        # Try partial match
        for device in devices:
            if device_name.lower() in device['name'].lower():
                return device
        
        return None
    
    def transfer_playback(self, device_id: str, play: bool = False) -> bool:
        """Transfer playback to device"""
        try:
            self.api_wrapper.put_transfer(device_id=device_id, play=play)
            logger.info(f"Transferred playback to device {device_id} (play={play})")
            return True
        except Exception as e:
            logger.error(f"Failed to transfer playback: {e}")
            return False
    
    def set_volume(self, device_id: str, volume_percent: int) -> bool:
        """Set device volume"""
        try:
            self.api_wrapper.put_volume(device_id=device_id, percent=volume_percent)
            logger.info(f"Set volume to {volume_percent}% for device {device_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to set volume: {e}")
            return False
    
    def start_playback(self, device_id: str, context_uri: str, retry_404_delay_s: float = 0.7) -> bool:
        """Start playback on device"""
        try:
            self.api_wrapper.put_play(
                device_id=device_id, 
                context_uri=context_uri,
                retry_404_delay_s=retry_404_delay_s
            )
            logger.info(f"Started playback on device {device_id} with context {context_uri}")
            return True
        except Exception as e:
            logger.error(f"Failed to start playback: {e}")
            return False
    
    def pause_playback(self, device_id: str) -> bool:
        """Pause playback on device"""
        try:
            self.api_wrapper.pause_playback(device_id=device_id)
            logger.info(f"Paused playback on device {device_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to pause playback: {e}")
            return False
    
    def get_current_playback(self) -> Optional[Dict[str, Any]]:
        """Get current playback state"""
        try:
            return self.api_wrapper.get_current_playback()
        except Exception as e:
            logger.error(f"Failed to get current playback: {e}")
            return None
    
    def is_device_online(self, device_name: str) -> bool:
        """Check if device is online and available"""
        device = self.get_device_by_name(device_name)
        return bool(device and device.get('is_active'))
    
    def wait_for_device(self, device_name: str, timeout_s: float = 20.0) -> Optional[CloudDevice]:
        """
        Wait for device to appear in Spotify API
        
        Args:
            device_name: Name of device to wait for
            timeout_s: Maximum time to wait
            
        Returns:
            CloudDevice if found, None if timeout
        """
        start_time = time.time()
        
        while time.time() - start_time < timeout_s:
            device = self.get_device_by_name(device_name)
            if device:
                logger.info(f"Device {device_name} found after {time.time() - start_time:.1f}s")
                return device
            
            time.sleep(0.5)
        
        logger.warning(f"Device {device_name} not found within {timeout_s}s")
        return None
    
    def get_device_health(self, device_name: str) -> Dict[str, Any]:
        """Get device health information"""
        device = self.get_device_by_name(device_name)
        
        if not device:
            return {
                "found": False,
                "online": False,
                "error": "Device not found in Spotify API"
            }
        
        return {
            "found": True,
            "online": device.get('is_active', False),
            "device_id": device.get('id'),
            "name": device.get('name'),
            "volume_percent": device.get('volume_percent'),
            "device_type": device.get('type'),
            "is_private_session": device.get('is_private_session'),
            "is_restricted": device.get('is_restricted')
        }
    
    def invalidate_cache(self) -> None:
        """Invalidate device cache to force fresh data"""
        self._device_cache["timestamp"] = 0
        logger.info("Device cache invalidated")

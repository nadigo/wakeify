import asyncio
import os
import json
import logging
import threading
import time
import traceback
import random
import mimetypes
from urllib.parse import quote
import socket
import xml.etree.ElementTree as ET
import subprocess
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional
from pathlib import Path
from contextlib import asynccontextmanager

# Prefer local playback package over site-packages (must run before alarm_playback imports)
import sys
from pathlib import Path as _Path

_LOCAL_PLAYBACK_DIR = str(_Path(__file__).resolve().parent.parent / "playback")
if _LOCAL_PLAYBACK_DIR not in sys.path:
    sys.path.insert(0, _LOCAL_PLAYBACK_DIR)

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
import spotipy
from alarm_playback.spotify_oauth import get_spotify_oauth, validate_oauth_state, clear_oauth_pending
from alarm_playback.spotify_service import (
    get_spotify_client as _service_get_spotify_client,
    get_api_wrapper,
    playlists_for_web,
    refresh_token_if_needed,
    reset_spotify_all,
    reset_spotify_runtime_clients,
)
import requests

# Monkey-patch input() to prevent interactive OAuth prompts in non-interactive environments
# This prevents spotipy from trying to read from stdin when it can't get a token
try:
    import builtins
    _original_input = getattr(builtins, 'input', None)
    
    def _non_interactive_input(prompt=''):
        """Raise EOFError immediately to prevent interactive OAuth prompts."""
        raise EOFError("Interactive input not available in non-interactive environment")
    
    if _original_input:
        # Replace input() with our non-interactive version
        builtins.input = _non_interactive_input
except Exception:
    # If monkey-patching fails, silently continue (shouldn't happen in normal operation)
    pass

# Import the comprehensive playback engine
from alarm_playback import AlarmPlaybackEngine
from alarm_playback.config import AlarmPlaybackConfig, DeviceProfile
from alarm_playback.token_storage import repair_token_scope_if_missing


# Import APScheduler for better scheduling
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# Import structured logging utilities
from alarm_playback.logging_utils import setup_logging

# Configure structured logging based on environment variables
log_level = os.getenv("LOG_LEVEL", "WARNING")
log_format = os.getenv("LOG_FORMAT", "text")
setup_logging(log_level=log_level, log_format=log_format)

logger = logging.getLogger(__name__)

# Define lifespan function that will be used by FastAPI
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan events."""
    # Startup
    global scheduler, alarm_config

    # Add app directory to path once so device_registry and other local imports work
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))

    logger.info("Starting Wakeify")
    load_data()
    load_health_check_settings()
    load_local_backup_settings()
    
    # Initialize alarm configuration
    alarm_config = AlarmPlaybackConfig()
    # Load device profiles from devices.json so Play Now can wake sleeping devices (PHANTOM, etc.)
    if DEVICES_FILE.exists():
        try:
            with open(DEVICES_FILE, "r") as f:
                dev_data = json.load(f)
            dev_list = dev_data.get("devices", dev_data) if isinstance(dev_data, dict) else (dev_data if isinstance(dev_data, list) else [])
            for d in dev_list:
                try:
                    alarm_config.targets.append(DeviceProfile(**d))
                except Exception:
                    pass
            if alarm_config.targets:
                logger.info(f"Loaded {len(alarm_config.targets)} device profiles from {DEVICES_FILE}")
        except Exception as e:
            logger.debug(f"Could not load device profiles: {e}")

    def _startup_reconcile():
        try:
            updated = _reconcile_all_device_profiles(timeout_s=2.0)
            if updated:
                logger.info("Startup reconcile corrected %d device profile(s)", updated)
        except Exception as e:
            logger.debug("Startup reconcile failed: %s", e)

    threading.Thread(target=_startup_reconcile, daemon=True).start()
    
    # Initialize scheduler - use TZ env for timezone (matches container/system TZ)
    scheduler_tz = os.getenv("TZ", "America/New_York")
    scheduler = BackgroundScheduler(timezone=scheduler_tz)
    scheduler.start()
    logger.info(f"Scheduler initialized (timezone={scheduler_tz})")
    
    schedule_alarms()
    schedule_health_check()
    
    # Start background device registration (generic for all devices)
    registration_thread = threading.Thread(target=background_device_registration, daemon=True)
    registration_thread.start()
    logger.info("Background device registration monitoring started (all devices)")
    
    # Start background cache refresh to keep device list warm
    cache_refresh_thread = threading.Thread(target=background_cache_refresh, daemon=True)
    cache_refresh_thread.start()
    logger.info("Background cache refresh started")

    # Proactive token refresh: keep Spotify token warm to avoid expiry during idle (tokens expire in ~1h)
    token_refresh_thread = threading.Thread(target=background_spotify_token_refresh, daemon=True)
    token_refresh_thread.start()
    logger.info("Background Spotify token refresh started")

    logger.info("Alarm system started")
    
    yield  # Application runs here
    
    # Shutdown
    global running
    running = False
    _stop_airplay_bridge()
    if scheduler:
        scheduler.shutdown()
        logger.info("Scheduler stopped")
    save_data()
    logger.info("Alarm system stopped")

app = FastAPI(title="Wakeify - Wake up and smell the coffee", lifespan=lifespan)

# Configuration
BASE_DIR = Path(os.getenv("BASE_DIR", "/data/wakeify"))
# Portainer stacks often mount .env but omit stack-level variable substitution
from dotenv import load_dotenv

load_dotenv(BASE_DIR / ".env")
# Determine app directory (where this script is located)
APP_DIR = Path(__file__).parent
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"

# Templates
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Static files (for favicon, etc.)
STATIC_DIR.mkdir(exist_ok=True)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

ALARMS_FILE = DATA_DIR / "alarms.json"
DEVICES_FILE = DATA_DIR / "devices.json"
TOKEN_FILE = DATA_DIR / "token.json"
HEALTH_CHECK_SETTINGS_FILE = DATA_DIR / "health_check_settings.json"
LOCAL_BACKUP_SETTINGS_FILE = DATA_DIR / "local_backup_settings.json"

# Spotify configuration
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI", "https://localhost/callback")

# Alarm configuration
DEFAULT_SPEAKER = os.getenv("DEFAULT_SPEAKER", "")
DEFAULT_VOLUME = int(os.getenv("DEFAULT_VOLUME", "30"))
DEFAULT_SHUFFLE = os.getenv("DEFAULT_SHUFFLE", "false").lower() == "true"

# Global variables
alarms: List[Dict[str, Any]] = []
devices: List[Dict[str, Any]] = []
spotify = None
last_playback_result: Dict[str, Any] = {}  # {alarm_id, success, message, timestamp} - set by run_alarm
spotify_lock = threading.Lock()  # Thread-safe access to spotify client
scheduler = None
running = True
alarm_config = None
health_check_settings: Dict[str, Any] = {
    "enabled": False,
    "interval_days": 3,
    "time": "09:00",
    "email": {
        "enabled": False,
        "recipient": "",
        "gmail_app_password": ""
    },
    "last_check": None,
    "last_status": None
}

# Local backup settings (System Status)
local_backup_settings: Dict[str, Any] = {
    "enabled": True,
    "folder": "/media/Music/Wake Up and Smell the Coffee",
    "extensions": [".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg"],
    "volume": 30,
    "device_name": "",
    "device_ip": "",
    "last_updated": None,
}

# Local backup protocol: primary is a companion HTTP receiver on the speaker LAN.
LOCAL_BACKUP_PROTOCOL_URL_TEMPLATE = os.getenv(
    "LOCAL_BACKUP_PROTOCOL_URL_TEMPLATE",
    "http://{ip}:8999/wakeify/local-backup/play",
)
AIRPLAY_FALLBACK_URL_TEMPLATE = os.getenv(
    "AIRPLAY_FALLBACK_URL_TEMPLATE",
    "http://{ip}:7000/wakeify/airplay/play",
)
WAKEIFY_PUBLIC_BASE_URL = os.getenv("WAKEIFY_PUBLIC_BASE_URL", "")
AIRPLAY_RAOP_PORT = int(os.getenv("AIRPLAY_RAOP_PORT", "7000"))
# Devialet Phantom and some speakers: set password if configured in device web UI
AIRPLAY_RAOP_PASSWORD = os.getenv("AIRPLAY_RAOP_PASSWORD", "").strip() or None
# "1"=AirPlay v1, "2"=AirPlay v2, "auto"=let pyatv choose
AIRPLAY_PROTOCOL_VERSION = (os.getenv("AIRPLAY_PROTOCOL_VERSION", "auto") or "auto").lower()

# AirPlay bridge runtime state
airplay_bridge_process: Optional[subprocess.Popen] = None
airplay_bridge_thread: Optional[threading.Thread] = None
airplay_stop_event = threading.Event()
airplay_bridge_lock = threading.Lock()
airplay_bridge_state: Dict[str, Any] = {
    "running": False,
    "target_ip": None,
    "started_at": None,
    "last_error": None,
    "current_track_url": None,
}

# Performance: Device cache
device_cache = None
device_cache_timestamp = None
device_cache_ttl = 600  # Cache for 10 minutes (increased from 5 minutes)
# Friendly name cache: maps (ip, port) -> (name, timestamp)
friendly_name_cache = {}
friendly_name_cache_ttl = 900  # Cache friendly names for 15 minutes (device names rarely change)

# Performance: Playlist cache
playlist_cache = None
playlist_cache_timestamp = None
playlist_cache_ttl = 300  # Cache playlists for 5 minutes

def _validate_token_file() -> bool:
    """
    Validate that token file exists, is not empty, and contains valid JSON.
    
    Non-destructive validation - does not delete files, only checks validity.
    Spotipy manages the token file, so we shouldn't delete it.
    
    Returns:
        True if token file is valid, False otherwise
    """
    from alarm_playback.token_storage import token_file_lock

    with token_file_lock:
        if not TOKEN_FILE.exists():
            return False

        # Check if file is empty
        if TOKEN_FILE.stat().st_size == 0:
            logger.warning(f"Token file {TOKEN_FILE} is empty (0 bytes). Spotipy will handle this.")
            return False

        # Check if file contains valid JSON
        try:
            with open(TOKEN_FILE, "r") as f:
                content = f.read().strip()
                if not content:
                    logger.warning(f"Token file {TOKEN_FILE} appears to be empty after reading.")
                    return False
                json.loads(content)  # Validate JSON
        except json.JSONDecodeError as e:
            logger.warning(f"Token file {TOKEN_FILE} contains invalid JSON: {e}. Spotipy will handle this.")
            return False
        except Exception as e:
            logger.error(f"Error validating token file: {e}")
            return False

    return True

def _invalidate_spotify_caches():
    """Invalidate all Spotify-related caches when authentication fails."""
    global playlist_cache, playlist_cache_timestamp, device_cache, device_cache_timestamp
    
    playlist_cache = None
    playlist_cache_timestamp = None
    device_cache = None
    device_cache_timestamp = None

def _check_token_exists() -> bool:
    """
    Check if a token file exists and is valid JSON.
    Trust spotipy's auth_manager to handle token refresh automatically during API calls.
    """
    return _validate_token_file()

def _recover_spotify_after_eof() -> None:
    """Fix token cache so Spotipy does not fall through to interactive OAuth (EOFError in Docker)."""
    try:
        repair_token_scope_if_missing()
        refresh_token_if_needed()
    except Exception as e:
        logger.debug(f"Spotify EOF recovery helper failed: {e}")
    _reset_spotify_client()


def _retry_spotify_api(operation, max_retries: int = 3, base_delay: float = 1.0):
    """
    Retry Spotify API call with exponential backoff.

    Args:
        operation: Callable taking the Spotify client: ``lambda c: c.devices()``.
            A fresh client is fetched each attempt so EOF recovery can rebuild auth state.
        max_retries: Maximum number of retry attempts
        base_delay: Base delay in seconds for exponential backoff

    Returns:
        Result of operation(client), or None if no Spotify client is available.

    Raises:
        Exception: If all retries fail
    """
    last_exception = None

    for attempt in range(max_retries):
        try:
            client = get_spotify_client()
            if client is None:
                return None
            return operation(client)
        except EOFError as e:
            # Spotipy tried interactive OAuth (stdin) — usually missing scope in token.json
            if attempt == 0:
                logger.warning(
                    "Spotify EOFError (interactive auth blocked); repairing token cache and retrying once: %s",
                    e,
                )
                _recover_spotify_after_eof()
                continue
            logger.error(f"EOFError in Spotify API call (attempt {attempt + 1}): {e}")
            raise
        except spotipy.SpotifyException as e:
            # Don't retry 401 (Unauthorized) - it's an auth issue
            if e.http_status == 401:
                logger.error(f"401 Unauthorized in Spotify API call (attempt {attempt + 1}): {e}")
                raise
            
            # Don't retry 4xx errors (client errors) except rate limiting
            if 400 <= e.http_status < 500 and e.http_status != 429:
                logger.error(f"Client error {e.http_status} in Spotify API call (attempt {attempt + 1}): {e}")
                raise
            
            last_exception = e
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                logger.warning(f"Spotify API error (attempt {attempt + 1}/{max_retries}): {e}. Retrying in {delay:.1f}s...")
                time.sleep(delay)
        except Exception as e:
            last_exception = e
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                logger.warning(f"Error in Spotify API call (attempt {attempt + 1}/{max_retries}): {e}. Retrying in {delay:.1f}s...")
                time.sleep(delay)
    
    # All retries failed
    logger.error(f"Spotify API call failed after {max_retries} attempts")
    raise last_exception

def get_spotify_client():
    """Authenticated Spotipy client (shared PKCE OAuth via spotify_service)."""
    global spotify

    if spotify is None:
        with spotify_lock:
            if spotify is None:
                if not _check_token_exists():
                    logger.warning(
                        "No token file found or token file is invalid. Spotify authentication required."
                    )
                    return None
                try:
                    repair_token_scope_if_missing()
                    refresh_token_if_needed()
                    spotify = _service_get_spotify_client()
                except EOFError as e:
                    logger.error(f"EOFError getting Spotify client: {e}")
                    return None
                except Exception as e:
                    logger.error(f"Error getting Spotify client: {e}")
                    return None
    return spotify

def _try_spotify_token_refresh() -> bool:
    """
    Attempt to refresh the Spotify token manually. Called before reset on 401.
    Returns True if refresh succeeded (caller should NOT reset), False otherwise.
    On invalid_grant, keep token file and require explicit user disconnect/re-auth.
    """
    try:
        if refresh_token_if_needed():
            logger.info("Spotify token refreshed successfully after 401 (avoiding reset)")
            return True
    except Exception as e:
        err_str = str(e).lower()
        if "invalid_grant" in err_str:
            logger.warning(
                "Spotify refresh failed with invalid_grant; keeping token file intact. "
                "Use /api/disconnect (or UI Disconnect) to explicitly clear credentials and reconnect."
            )
        logger.debug(f"Manual token refresh failed (will reset): {e}")
    return False


def _reset_spotify_client():
    """Reset Spotify client and invalidate caches (thread-safe)."""
    global spotify

    with spotify_lock:
        spotify = None
        reset_spotify_runtime_clients()
        _invalidate_spotify_caches()


def _reset_spotify_client_on_401():
    """On 401: try manual token refresh first; only reset if that fails."""
    if _try_spotify_token_refresh():
        return
    _reset_spotify_client()


SPOTIFY_CONNECT_PATH = "/connect/spotify"


def start_spotify_login_redirect() -> str:
    """Start OAuth (PKCE). Only call when the user explicitly connects—not on every page view."""
    return get_spotify_oauth().get_authorize_url()

def load_data():
    """Load alarms and devices from files."""
    global alarms, devices
    
    # Load alarms
    if ALARMS_FILE.exists():
        try:
            with open(ALARMS_FILE, 'r') as f:
                data = json.load(f)
            alarms = data if isinstance(data, list) else []
        except Exception as e:
            logger.error(f"Error loading alarms: {e}")
            alarms = []

    # Load devices
    if DEVICES_FILE.exists():
        try:
            with open(DEVICES_FILE, 'r') as f:
                data = json.load(f)
            devices = data.get("devices", data) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if not isinstance(devices, list):
                devices = []
        except Exception as e:
            logger.error(f"Error loading devices: {e}")
            devices = []

def save_data():
    """Save alarms and devices to files."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(ALARMS_FILE, 'w') as f:
            json.dump(alarms, f, indent=2)
        with open(DEVICES_FILE, 'w') as f:
            json.dump(devices, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving data: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")

def load_health_check_settings():
    """Load health check settings from file."""
    global health_check_settings

    if HEALTH_CHECK_SETTINGS_FILE.exists() and HEALTH_CHECK_SETTINGS_FILE.stat().st_size > 0:
        try:
            with open(HEALTH_CHECK_SETTINGS_FILE, 'r') as f:
                content = f.read().strip()
                if not content:
                    return
                loaded_settings = json.loads(content)
                if not isinstance(loaded_settings, dict):
                    return
                # Merge with defaults - update only the keys that exist in loaded_settings
                for key, value in loaded_settings.items():
                    health_check_settings[key] = value
                # Ensure email dict exists
                if "email" not in health_check_settings:
                    health_check_settings["email"] = {
                        "enabled": False,
                        "recipient": "",
                        "gmail_app_password": ""
                    }
        except Exception as e:
            logger.error(f"Error loading health check settings: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            # Keep defaults


def load_local_backup_settings():
    """Load local backup settings from file."""
    global local_backup_settings
    if LOCAL_BACKUP_SETTINGS_FILE.exists() and LOCAL_BACKUP_SETTINGS_FILE.stat().st_size > 0:
        try:
            with open(LOCAL_BACKUP_SETTINGS_FILE, "r") as f:
                content = f.read().strip()
                if not content:
                    return
                loaded = json.loads(content)
                if not isinstance(loaded, dict):
                    return
                for key, value in loaded.items():
                    local_backup_settings[key] = value
        except Exception as e:
            logger.error(f"Error loading local backup settings: {e}")


def save_local_backup_settings():
    """Save local backup settings to file."""
    try:
        local_backup_settings["last_updated"] = time.time()
        with open(LOCAL_BACKUP_SETTINGS_FILE, "w") as f:
            json.dump(local_backup_settings, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving local backup settings: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise

def save_health_check_settings():
    """Save health check settings to file."""
    try:
        # Ensure data directory exists
        data_dir = HEALTH_CHECK_SETTINGS_FILE.parent
        if not data_dir.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Created data directory: {data_dir}")
        
        # Ensure email dict exists before saving
        if "email" not in health_check_settings:
            health_check_settings["email"] = {
                "enabled": False,
                "recipient": "",
                "gmail_app_password": ""
            }
        
        with open(HEALTH_CHECK_SETTINGS_FILE, 'w') as f:
            json.dump(health_check_settings, f, indent=2)
        logger.info(f"Health check settings saved to {HEALTH_CHECK_SETTINGS_FILE}")
    except Exception as e:
        logger.error(f"Error saving health check settings: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise  # Re-raise so caller can handle it

def run_health_check() -> Dict[str, Any]:
    """
    Run health check to verify Spotify connection and device availability.
    
    Returns:
        Dictionary with health check results including:
        - timestamp: When check was performed
        - spotify_connection: Status of Spotify connection
        - devices: List of device statuses for active alarms
        - overall_status: "healthy", "warning", or "error"
        - issues: List of issues found
    """
    logger.info("Running health check...")
    check_time = time.time()
    results = {
        "timestamp": check_time,
        "spotify_connection": {
            "status": "unknown",
            "token_valid": False,
            "api_accessible": False,
            "error": None
        },
        "devices": [],
        "overall_status": "healthy",
        "issues": []
    }
    
    try:
        # Check Spotify connection (try token refresh first if client unavailable - aligns with UI)
        try:
            sp = get_spotify_client()
            if not sp:
                # Try proactive refresh - token may have expired; UI may have succeeded with different timing
                try:
                    if refresh_token_if_needed():
                        _reset_spotify_client()
                        sp = get_spotify_client()
                        logger.info("Health check: token refreshed, retrying Spotify connection")
                except Exception as refresh_err:
                    logger.debug(f"Health check token refresh failed: {refresh_err}")
            if sp:
                results["spotify_connection"]["token_valid"] = True
                results["spotify_connection"]["status"] = "connected"
                
                # Test API accessibility
                try:
                    devices_response = _retry_spotify_api(lambda c: c.devices(), max_retries=2)
                    spotify_devices = (devices_response or {}).get('devices', [])
                    results["spotify_connection"]["api_accessible"] = True
                    logger.info(f"Spotify API accessible, found {len(spotify_devices)} devices")
                except Exception as e:
                    results["spotify_connection"]["api_accessible"] = False
                    results["spotify_connection"]["error"] = str(e)
                    results["spotify_connection"]["status"] = "api_error"
                    results["issues"].append(f"Spotify API not accessible: {e}")
                    logger.warning(f"Spotify API not accessible: {e}")
                    # If 401, try token refresh and retry once (align with UI recovery)
                    if "401" in str(e):
                        if _try_spotify_token_refresh():
                            try:
                                _reset_spotify_client()
                                sp = get_spotify_client()
                                if sp:
                                    devices_response = _retry_spotify_api(lambda c: c.devices(), max_retries=2)
                                    spotify_devices = (devices_response or {}).get('devices', [])
                                    results["spotify_connection"]["api_accessible"] = True
                                    results["spotify_connection"]["status"] = "connected"
                                    results["spotify_connection"]["error"] = None
                                    results["issues"] = [i for i in results["issues"] if "Spotify API not accessible" not in i]
                                    logger.info("Health check: recovered from 401 after token refresh")
                            except Exception:
                                pass
            else:
                results["spotify_connection"]["status"] = "disconnected"
                results["spotify_connection"]["error"] = "No Spotify client available"
                results["issues"].append("Spotify not connected - authentication required")
                logger.warning("Spotify not connected")
        except Exception as e:
            results["spotify_connection"]["status"] = "error"
            results["spotify_connection"]["error"] = str(e)
            results["issues"].append(f"Spotify connection error: {e}")
            logger.error(f"Error checking Spotify connection: {e}")
        
        # Get active alarms
        active_alarms = [a for a in alarms if a.get('active', True)]
        logger.info(f"Checking {len(active_alarms)} active alarms")
        
        # Get Spotify devices for checking
        spotify_devices = []
        if results["spotify_connection"]["api_accessible"]:
            try:
                sp = get_spotify_client()
                if sp:
                    devices_response = _retry_spotify_api(lambda c: c.devices(), max_retries=2)
                    spotify_devices = (devices_response or {}).get('devices', [])
            except Exception:
                pass  # Already handled above
        
        # Load device profiles for name matching (Spotify may use different names than alarm config)
        device_profiles = {}
        try:
            if DEVICES_FILE.exists():
                with open(DEVICES_FILE, 'r') as f:
                    dev_data = json.load(f)
                dev_list = dev_data.get('devices', dev_data) if isinstance(dev_data, dict) else (dev_data if isinstance(dev_data, list) else [])
                for d in dev_list:
                    try:
                        profile = DeviceProfile(**d)
                        device_profiles[profile.name.lower().strip()] = profile
                        if profile.instance_name:
                            device_profiles[profile.instance_name.lower().strip()] = profile
                    except Exception:
                        pass
        except Exception:
            pass
        
        def _matching_names_for_device(device_name: str) -> List[str]:
            """Return all names that should match this device (from profile or just device_name)."""
            key = device_name.lower().strip()
            if key in device_profiles:
                return [n for n in device_profiles[key].get_all_matching_names() if n]
            return [device_name]
        
        # Check each active alarm's device
        for alarm in active_alarms:
            device_name = alarm.get('device_name', DEFAULT_SPEAKER)
            alarm_id = alarm.get('id', 'unknown')
            alarm_time = f"{alarm.get('hour', 0):02d}:{alarm.get('minute', 0):02d}"
            
            device_status = {
                "device_name": device_name,
                "alarm_id": alarm_id,
                "alarm_time": alarm_time,
                "available_in_spotify": False,
                "is_active": False,
                "mdns_discoverable": False,
                "issues": []
            }
            
            # Check if device is in Spotify API (use profile's known names for matching)
            matching_names = {n.lower().strip() for n in _matching_names_for_device(device_name)}
            if spotify_devices and matching_names:
                for spotify_device in spotify_devices:
                    spotify_device_name = (spotify_device.get('name') or '').strip()
                    if spotify_device_name.lower() in matching_names:
                        device_status["available_in_spotify"] = True
                        device_status["is_active"] = spotify_device.get('is_active', False)
                        device_status["device_id"] = spotify_device.get('id')
                        break

            # Check mDNS discovery - sleeping devices may still be discoverable; alarm prewarm will wake them
            try:
                from alarm_playback.discovery import discover_all_connect_devices
                discovered_devices = discover_all_connect_devices(timeout_s=3.0)
                mdn_matching = matching_names
                for discovered in discovered_devices:
                    discovered_name = (discovered.instance_name or "").strip()
                    friendly_name = None
                    try:
                        if alarm_config:
                            from device_registry import DeviceRegistry
                            device_registry = DeviceRegistry(alarm_config)
                            friendly_name = device_registry._extract_friendly_name(discovered)
                    except Exception:
                        pass
                    for c in [friendly_name, discovered_name]:
                        if c and c.lower().strip() in mdn_matching:
                            device_status["mdns_discoverable"] = True
                            break
                    if device_status["mdns_discoverable"]:
                        break
            except Exception:
                pass

            # Device has static config (ip + cpath) - alarm can wake it even when sleeping
            key = device_name.lower().strip()
            profile = device_profiles.get(key)
            has_wakeable_config = bool(profile and profile.ip and profile.cpath)

            if not device_status["available_in_spotify"]:
                # Spotify API only returns online devices; off/sleeping devices won't appear
                device_status["issues"].append(f"Device '{device_name}' not in Spotify list (may be off or sleeping)")
                # Don't add to results.issues when device is discoverable or has static config - alarm will wake it
                device_reachable = device_status["mdns_discoverable"] or has_wakeable_config
                if results["spotify_connection"]["api_accessible"] and not device_reachable:
                    results["issues"].append(f"Alarm '{alarm_id}' ({alarm_time}): Device '{device_name}' not available in Spotify")

            results["devices"].append(device_status)
        
        # Determine overall status
        if results["spotify_connection"]["status"] != "connected":
            results["overall_status"] = "error"
        elif results["issues"]:
            # Check if any devices are unavailable
            unavailable_devices = [d for d in results["devices"] if not d["available_in_spotify"]]
            if unavailable_devices:
                results["overall_status"] = "warning"
            else:
                results["overall_status"] = "healthy"
        else:
            results["overall_status"] = "healthy"
        
        logger.info(f"Health check completed: {results['overall_status']} ({len(results['issues'])} issues)")
        return results
    except Exception as e:
        # Catch any unexpected errors and return error result
        logger.error(f"Unexpected error in health check: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        results["overall_status"] = "error"
        results["issues"].append(f"Health check failed with error: {str(e)}")
        results["spotify_connection"]["status"] = "error"
        results["spotify_connection"]["error"] = f"Unexpected error: {str(e)}"
        return results

def send_health_check_email(health_results: Dict[str, Any]) -> bool:
    """
    Send health check results via Gmail SMTP.
    
    Args:
        health_results: Results from run_health_check()
        
    Returns:
        True if email sent successfully, False otherwise
    """
    email_config = health_check_settings.get("email", {})
    
    if not email_config.get("enabled", False):
        return False
    
    recipient = email_config.get("recipient", "")
    app_password = email_config.get("gmail_app_password", "")
    
    if not recipient or not app_password:
        logger.warning("Email notifications enabled but recipient or password not configured")
        return False
    
    # Only send email if there are issues
    issues_list = health_results.get("issues", [])
    if health_results["overall_status"] == "healthy" and len(issues_list) == 0:
        return False
    
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        
        # Extract sender email from recipient (assuming same account)
        sender_email = recipient
        
        # Create message
        msg = MIMEMultipart()
        msg['From'] = sender_email
        msg['To'] = recipient
        msg['Subject'] = f"Wakeify Health Check Alert - {health_results['overall_status'].upper()}"
        
        # Build email body
        timestamp_str = datetime.fromtimestamp(health_results['timestamp']).strftime('%Y-%m-%d %H:%M:%S')
        
        body_lines = [
            "Wakeify Health Check Results",
            f"Timestamp: {timestamp_str}",
            "",
            f"Overall Status: {health_results['overall_status'].upper()}",
            "",
            "Spotify Connection:",
            f"  Status: {health_results['spotify_connection']['status']}",
            f"  Token Valid: {health_results['spotify_connection']['token_valid']}",
            f"  API Accessible: {health_results['spotify_connection']['api_accessible']}",
        ]
        
        if health_results['spotify_connection'].get('error'):
            body_lines.append(f"  Error: {health_results['spotify_connection']['error']}")
        
        body_lines.append("")
        body_lines.append("Device Status:")
        
        for device in health_results['devices']:
            status_icon = "✓" if device['available_in_spotify'] else "✗"
            body_lines.append(f"  {status_icon} {device['device_name']}")
            body_lines.append(f"    Alarm: {device['alarm_time']} (ID: {device['alarm_id']})")
            if device['available_in_spotify']:
                body_lines.append("    Status: Available in Spotify API")
                if device.get('is_active'):
                    body_lines.append("    Active: Yes")
            else:
                body_lines.append("    Status: NOT available in Spotify API")
            if device.get('mdns_discoverable'):
                body_lines.append("    mDNS: Discoverable")
            if device.get('issues'):
                for issue in device['issues']:
                    body_lines.append(f"    Issue: {issue}")
            body_lines.append("")
        
        if health_results['issues']:
            body_lines.append("Issues Found:")
            for issue in health_results['issues']:
                body_lines.append(f"  - {issue}")
            body_lines.append("")
        
        body_lines.extend([
            "Troubleshooting Steps:",
            "1. Check that devices are powered on and connected to the network",
            "2. Open Spotify app on your phone or computer",
            "3. Look for the device in available devices list",
            "4. Select the device and play any song to authenticate it",
            "5. Wait a few seconds, then check again",
            "6. Verify network connectivity if mDNS discovery fails",
            "",
            "If Spotify connection is lost:",
            "1. Go to Wakeify web interface",
            "2. Click 'Connect Spotify' to re-authenticate",
            "3. Verify token is saved correctly",
        ])
        
        body = "\n".join(body_lines)
        msg.attach(MIMEText(body, 'plain'))
        
        # Send email via Gmail SMTP
        try:
            server = smtplib.SMTP('smtp.gmail.com', 587)
            server.set_debuglevel(0)
            server.starttls()
            server.login(sender_email, app_password)
            server.send_message(msg)
            server.quit()
            logger.info(f"Health check email sent successfully to {recipient}")
            return True
        except smtplib.SMTPAuthenticationError as e:
            logger.error(f"Gmail authentication failed: {e}")
            return False
        except smtplib.SMTPException as e:
            logger.error(f"SMTP error sending email: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error sending email: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            return False
            
    except Exception as e:
        logger.error(f"Error preparing health check email: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        return False

def get_playlist_name(playlist_uri: str) -> str:
    """Get playlist name from Spotify API."""
    try:
        sp = get_spotify_client()
        if not sp:
            return "Unknown Playlist"
        
        # Extract playlist ID from URI
        if ":" in playlist_uri:
            playlist_id = playlist_uri.split(":")[-1]
        else:
            playlist_id = playlist_uri
        
        playlist = sp.playlist(playlist_id)
        return playlist.get('name', 'Unknown Playlist')
    except Exception as e:
        logger.error(f"Error getting playlist name: {e}")
        return "Unknown Playlist"


def _public_base_url() -> str:
    if WAKEIFY_PUBLIC_BASE_URL:
        return WAKEIFY_PUBLIC_BASE_URL.rstrip("/")
    if SPOTIFY_REDIRECT_URI and (SPOTIFY_REDIRECT_URI.startswith("http://") or SPOTIFY_REDIRECT_URI.startswith("https://")):
        return SPOTIFY_REDIRECT_URI.split("/callback")[0].rstrip("/")
    return "https://localhost"


def _sync_local_backup_ip_for_profile(profile) -> None:
    """Keep local-backup device_ip aligned when a profile's network address changes."""
    global local_backup_settings
    backup_name = (local_backup_settings.get("device_name") or "").strip()
    if not backup_name or not profile or not profile.ip:
        return
    if backup_name.lower().strip() != (profile.name or "").lower().strip():
        return
    current_ip = (local_backup_settings.get("device_ip") or "").strip()
    if current_ip != profile.ip:
        local_backup_settings["device_ip"] = profile.ip
        save_local_backup_settings()
        logger.info("Updated local backup device_ip for %s to %s", backup_name, profile.ip)


def _save_device_profiles() -> None:
    """Persist alarm_config.targets to devices.json."""
    if not alarm_config:
        return
    try:
        device_data = {
            "devices": [d.model_dump() for d in alarm_config.targets],
            "last_updated": str(time.time()),
        }
        with open(DEVICES_FILE, "w") as f:
            json.dump(device_data, f, indent=2)
    except Exception as e:
        logger.error("Failed to save device profiles: %s", e)


def _reconcile_all_device_profiles(timeout_s: float = 2.0) -> int:
    """Reconcile every stored profile against live mDNS. Returns count updated."""
    if not alarm_config or not alarm_config.targets:
        return 0
    try:
        from device_registry import DeviceRegistry
        registry = DeviceRegistry(alarm_config)
        updated = 0
        for profile in list(alarm_config.targets):
            if registry.reconcile_profile_network(profile, timeout_s=timeout_s):
                _sync_local_backup_ip_for_profile(profile)
                updated += 1
        return updated
    except Exception as e:
        logger.debug("Reconcile all profiles failed: %s", e)
        return 0


def _reconcile_device_profile(device_name: str, timeout_s: float = 2.0):
    """Resolve live speaker address via mDNS and correct stale devices.json cache."""
    if not alarm_config or not device_name:
        return None
    try:
        from device_registry import DeviceRegistry
        registry = DeviceRegistry(alarm_config)
        profile = registry.find_profile(device_name)
        if not profile:
            return None
        if registry.reconcile_profile_network(profile, timeout_s=timeout_s):
            _sync_local_backup_ip_for_profile(profile)
        return profile
    except Exception as e:
        logger.debug("Device network reconcile failed for %s: %s", device_name, e)
        return None


def _refresh_device_profile_ip(device_name: str, timeout_s: float = 2.0):
    """Backward-compatible alias."""
    return _reconcile_device_profile(device_name, timeout_s=timeout_s)


def _resolve_device_ip(device_name: str) -> Optional[str]:
    profile = _refresh_device_profile_ip(device_name, timeout_s=1.5)
    if profile and profile.ip:
        return profile.ip
    try:
        for d in devices:
            if d.get("name") == device_name and d.get("ip"):
                return d.get("ip")
    except Exception:
        pass
    try:
        if alarm_config:
            for profile in alarm_config.targets:
                if profile.name == device_name and profile.ip:
                    return profile.ip
    except Exception:
        pass
    return None


def _local_backup_folder() -> Optional[Path]:
    if not local_backup_settings.get("enabled"):
        return None
    folder = (local_backup_settings.get("folder") or "/media/Music/Wake Up and Smell the Coffee").strip()
    if not folder:
        return None
    p = Path(folder)
    if not p.exists() or not p.is_dir():
        return None
    return p


def _list_audio_files(folder: Path) -> List[Path]:
    exts = set([e.lower() for e in (local_backup_settings.get("extensions") or [])])
    files: List[Path] = []
    for child in folder.iterdir():
        # Ignore hidden metadata files (e.g. macOS AppleDouble "._*")
        if child.name.startswith("."):
            continue
        if child.is_file() and child.suffix.lower() in exts:
            files.append(child)
    return sorted(files)


def _compute_alarm_stop_deadline(alarm: Dict[str, Any]) -> Optional[float]:
    """Compute next stop-time deadline for alarm (unix timestamp)."""
    stop_hour = alarm.get("stop_hour")
    stop_minute = alarm.get("stop_minute")
    if stop_hour is None or stop_minute is None:
        return None
    try:
        now = datetime.now()
        stop_dt = now.replace(hour=int(stop_hour), minute=int(stop_minute), second=0, microsecond=0)
        if stop_dt <= now:
            stop_dt = stop_dt + timedelta(days=1)
        return stop_dt.timestamp()
    except Exception:
        return None


def _trigger_local_backup_fallback(alarm: Dict[str, Any], failure_reason: str) -> bool:
    """Trigger local backup only if alarm has fallback enabled."""
    if not alarm.get("fallback", False):
        return False
    folder = _local_backup_folder()
    if not folder:
        return False

    device_name = (local_backup_settings.get("device_name") or "").strip()
    device_ip = (local_backup_settings.get("device_ip") or "").strip()
    if not device_name:
        logger.error("Local backup enabled but no backup device configured")
        return False
    target_ip = device_ip or _resolve_device_ip(device_name)
    if not target_ip:
        logger.error(f"Local backup fallback could not resolve IP for device '{device_name}'")
        return False

    audio_files = _list_audio_files(folder)
    if not audio_files:
        logger.error(f"Local backup enabled but no playable files found in '{folder}'")
        return False

    random.shuffle(audio_files)
    base_url = _public_base_url()
    track_urls = [f"{base_url}/api/local-backup/files?path={quote(str(p))}" for p in audio_files]
    track_paths = [str(p) for p in audio_files]

    stop_deadline_ts = _compute_alarm_stop_deadline(alarm)
    vol = int(alarm.get("volume") if alarm.get("volume") is not None else local_backup_settings.get("volume", DEFAULT_VOLUME))

    payload = {
        "protocol": "wakeify-local-backup-v1",
        "reason": failure_reason,
        "alarm_id": alarm.get("id"),
        "device_name": device_name,
        "device_ip": target_ip,
        "volume": vol,
        "shuffle": True,
        "tracks": track_urls,
    }

    # Protocol 1: built-in AirPlay bridge (pyatv RAOP - streams local files to AirPlay speakers)
    try:
        if _try_airplay_bridge_playback(
            target_ip,
            track_paths,
            vol,
            stop_deadline_ts,
        ):
            logger.info(f"Local backup AirPlay bridge started for {device_name}")
            return True
    except Exception as e:
        logger.error(f"Built-in AirPlay bridge failed: {e}")

    # Protocol 2: external AirPlay bridge endpoint (optional)
    try:
        airplay_url = AIRPLAY_FALLBACK_URL_TEMPLATE.format(ip=target_ip)
        airplay_payload = {
            **payload,
            "protocol": "airplay_fallback",
        }
        airplay_resp = requests.post(airplay_url, json=airplay_payload, timeout=12)
        if 200 <= airplay_resp.status_code < 300:
            logger.info(f"Local backup AirPlay fallback accepted by bridge at {airplay_url}")
            return True
        logger.error(f"AirPlay bridge rejected request ({airplay_resp.status_code}): {airplay_resp.text[:300]}")
    except Exception as e:
        logger.error(f"AirPlay fallback request failed: {e}")

    return False


def _discover_upnp_avtransport_control_url(target_ip: str, timeout_s: float = 2.0) -> Optional[str]:
    """
    Discover UPnP MediaRenderer AVTransport control URL for the target device IP.
    """
    ssdp_request = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        "MAN: \"ssdp:discover\"\r\n"
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n"
        "\r\n"
    ).encode("utf-8")

    candidates: List[str] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.settimeout(timeout_s)
        sock.sendto(ssdp_request, ("239.255.255.250", 1900))
        start = time.time()
        while time.time() - start < timeout_s:
            try:
                data, _ = sock.recvfrom(8192)
            except socket.timeout:
                break
            text = data.decode("utf-8", errors="ignore")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            location = None
            for line in lines:
                if line.lower().startswith("location:"):
                    location = line.split(":", 1)[1].strip()
                    break
            if location:
                candidates.append(location)
    finally:
        sock.close()

    for location in candidates:
        try:
            resp = requests.get(location, timeout=3)
            if not resp.ok:
                continue
            root = ET.fromstring(resp.text)
            ns = {"upnp": "urn:schemas-upnp-org:device-1-0"}
            url_base = root.findtext("upnp:URLBase", default="", namespaces=ns)
            if not url_base:
                # Derive base from LOCATION URL
                parts = location.split("/", 3)
                if len(parts) >= 3:
                    url_base = f"{parts[0]}//{parts[2]}"

            device_elems = root.findall(".//upnp:device", ns)
            for dev in device_elems:
                service_list = dev.find("upnp:serviceList", ns)
                if service_list is None:
                    continue
                for service in service_list.findall("upnp:service", ns):
                    stype = service.findtext("upnp:serviceType", default="", namespaces=ns)
                    if "AVTransport" not in stype:
                        continue
                    control_url = service.findtext("upnp:controlURL", default="", namespaces=ns)
                    if not control_url:
                        continue
                    if control_url.startswith("http://") or control_url.startswith("https://"):
                        final_url = control_url
                    else:
                        final_url = f"{url_base.rstrip('/')}/{control_url.lstrip('/')}"
                    if target_ip in final_url:
                        return final_url
                    # Keep a fallback candidate
                    if final_url:
                        return final_url
        except Exception:
            continue
    return None


def _upnp_soap(control_url: str, service: str, action: str, body_xml: str, timeout_s: float = 5.0) -> requests.Response:
    soap_body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f"{body_xml}"
        "</s:Body>"
        "</s:Envelope>"
    )
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"{service}#{action}"',
    }
    return requests.post(control_url, data=soap_body.encode("utf-8"), headers=headers, timeout=timeout_s)


def _try_upnp_playback(target_ip: str, track_urls: List[str]) -> bool:
    """
    Try direct UPnP playback. Uses first shuffled track for immediate fallback start.
    """
    if not track_urls:
        return False
    control_url = _discover_upnp_avtransport_control_url(target_ip)
    if not control_url:
        logger.warning(f"No UPnP AVTransport endpoint discovered for {target_ip}")
        return False

    service = "urn:schemas-upnp-org:service:AVTransport:1"
    first_url = track_urls[0]

    set_uri = (
        f'<u:SetAVTransportURI xmlns:u="{service}">'
        "<InstanceID>0</InstanceID>"
        f"<CurrentURI>{first_url}</CurrentURI>"
        "<CurrentURIMetaData></CurrentURIMetaData>"
        "</u:SetAVTransportURI>"
    )
    play = (
        f'<u:Play xmlns:u="{service}">'
        "<InstanceID>0</InstanceID>"
        "<Speed>1</Speed>"
        "</u:Play>"
    )

    set_resp = _upnp_soap(control_url, service, "SetAVTransportURI", set_uri)
    if not (200 <= set_resp.status_code < 300):
        logger.warning(f"UPnP SetAVTransportURI failed ({set_resp.status_code})")
        return False

    play_resp = _upnp_soap(control_url, service, "Play", play)
    if not (200 <= play_resp.status_code < 300):
        logger.warning(f"UPnP Play failed ({play_resp.status_code})")
        return False

    return True


def _stop_airplay_bridge() -> None:
    """Stop current AirPlay bridge process if running."""
    global airplay_bridge_process, airplay_bridge_thread
    airplay_stop_event.set()
    with airplay_bridge_lock:
        proc = airplay_bridge_process
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        airplay_bridge_process = None
        thread = airplay_bridge_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
        airplay_bridge_thread = None
        airplay_bridge_state.update({
            "running": False,
            "target_ip": None,
            "started_at": None,
            "current_track_url": None,
        })


def _airplay_pyatv_cycle_worker(
    target_ip: str,
    track_paths: List[str],
    volume_percent: int,
    stop_deadline_ts: Optional[float],
) -> None:
    """
    Built-in AirPlay bridge: pyatv streams local files via RAOP to AirPlay speakers.
    Runs in a background thread with its own asyncio event loop.
    Forces AirPlay v1 for compatibility (some AirPlay 2 devices fail with v2).
    """
    try:
        from pyatv import scan, connect
        from pyatv.const import Protocol
        from pyatv.storage.memory_storage import MemoryStorage
        from pyatv.settings import AirPlayVersion

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            storage = MemoryStorage()
            await storage.load()
            atvs = await scan(loop, hosts=[target_ip], storage=storage)
            if not atvs:
                airplay_bridge_state["last_error"] = f"No AirPlay device found at {target_ip}. Ensure speaker is on, same LAN, and AirPlay enabled."
                logger.warning(airplay_bridge_state["last_error"])
                return
            conf = atvs[0]
            if AIRPLAY_RAOP_PASSWORD:
                raop = conf.get_service(Protocol.RAOP)
                if raop:
                    raop.password = AIRPLAY_RAOP_PASSWORD
            settings = await storage.get_settings(conf)
            if AIRPLAY_PROTOCOL_VERSION == "1":
                settings.protocols.raop.protocol_version = AirPlayVersion.V1
            elif AIRPLAY_PROTOCOL_VERSION == "2":
                settings.protocols.raop.protocol_version = AirPlayVersion.V2
            else:
                settings.protocols.raop.protocol_version = AirPlayVersion.Auto
            await storage.save()
            atv = await connect(conf, loop, storage=storage)
            try:
                # Set alarm volume once; pyatv resets volume on each stream_file unless blocked
                if volume_percent >= 0:
                    await atv.audio.set_volume(float(volume_percent))

                async def _preserve_user_volume(_level: float) -> None:
                    pass

                atv.audio.set_volume = _preserve_user_volume

                idx = 0
                while not airplay_stop_event.is_set():
                    if stop_deadline_ts and time.time() >= stop_deadline_ts:
                        break
                    path = track_paths[idx % len(track_paths)]
                    if not Path(path).exists():
                        logger.warning(f"Local backup file missing: {path}")
                        idx += 1
                        continue
                    airplay_bridge_state.update({
                        "running": True,
                        "target_ip": target_ip,
                        "started_at": time.time(),
                        "current_track_url": path,
                        "last_error": None,
                    })
                    stream_task = asyncio.create_task(atv.stream.stream_file(path))
                    # Poll for stop while streaming
                    while not stream_task.done():
                        if airplay_stop_event.is_set() or (stop_deadline_ts and time.time() >= stop_deadline_ts):
                            stream_task.cancel()
                            try:
                                await stream_task
                            except asyncio.CancelledError:
                                pass
                            break
                        await asyncio.sleep(0.5)
                    else:
                        try:
                            await stream_task
                        except Exception as e:
                            logger.warning(f"pyatv stream_file error: {e}")
                            airplay_bridge_state["last_error"] = str(e)
                    idx += 1
            finally:
                await asyncio.gather(*atv.close())

        asyncio.run(_run())
    except ImportError as e:
        airplay_bridge_state["last_error"] = f"pyatv not installed: {e}"
        logger.error(airplay_bridge_state["last_error"])
    except Exception as e:
        airplay_bridge_state["last_error"] = str(e)
        logger.error(f"AirPlay pyatv bridge failed: {e}")
    finally:
        with airplay_bridge_lock:
            airplay_bridge_state.update({
                "running": False,
                "target_ip": None,
                "started_at": None,
                "current_track_url": None,
            })


def _try_airplay_bridge_playback(
    target_ip: str,
    track_paths: List[str],
    volume_percent: int,
    stop_deadline_ts: Optional[float],
) -> bool:
    """
    Try built-in AirPlay bridge playback via pyatv (RAOP).
    track_paths: list of local file paths (MP3, WAV, FLAC, OGG supported by pyatv).
    If stop_deadline_ts is set, keeps cycling files until deadline.
    """
    if not track_paths:
        return False
    _stop_airplay_bridge()
    airplay_stop_event.clear()

    global airplay_bridge_thread
    thread = threading.Thread(
        target=_airplay_pyatv_cycle_worker,
        args=(target_ip, track_paths, volume_percent, stop_deadline_ts),
        daemon=True,
    )
    airplay_bridge_thread = thread
    thread.start()
    # Give worker a moment to connect; if it fails fast, we'll see last_error
    time.sleep(2.0)
    if airplay_bridge_state.get("last_error") and not airplay_bridge_state.get("running"):
        return False
    return True


def _check_tcp_port(host: str, port: int, timeout_s: float = 1.5) -> Dict[str, Any]:
    """Quick TCP connectivity probe."""
    start = time.time()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        result = sock.connect_ex((host, port))
        elapsed_ms = int((time.time() - start) * 1000)
        return {
            "host": host,
            "port": port,
            "open": result == 0,
            "connect_ex": result,
            "elapsed_ms": elapsed_ms,
        }
    except Exception as e:
        return {
            "host": host,
            "port": port,
            "open": False,
            "error": str(e),
        }
    finally:
        try:
            sock.close()
        except Exception:
            pass

def run_alarm(alarm: Dict[str, Any]) -> None:
    """Execute alarm using comprehensive playback engine with T-60s timeline."""
    global last_playback_result
    alarm_id = alarm.get("id", "unknown")
    try:
        playlist_name = alarm.get('playlist_name', 'Unknown Playlist')
        alarm_id = alarm.get('id')
        logger.info(f"Running alarm {alarm_id}: {playlist_name}")
        
        target_device_name = alarm.get("device_name", DEFAULT_SPEAKER)
        playlist_uri = alarm.get("playlist_uri")
        
        if not playlist_uri:
            logger.error(f"No playlist URI found in alarm {alarm_id}")
            last_playback_result = {
                "alarm_id": alarm_id,
                "success": False,
                "message": "No playlist selected for this alarm",
                "timestamp": time.time(),
                "error": "missing_playlist_uri",
            }
            return
        
        # Use comprehensive playback engine
        # Try to get existing device profile first (case-insensitive - alarm may have "PHANTOM", profile "Phantom")
        device_profile = None
        target_lower = target_device_name.lower().strip()
        for profile in alarm_config.targets:
            if (profile.name or "").lower().strip() == target_lower:
                device_profile = profile
                break

        if device_profile:
            reconciled = _reconcile_device_profile(target_device_name, timeout_s=2.0)
            if reconciled:
                device_profile = reconciled
        
        # If no profile found, try to discover the device via mDNS and create profile with IP
        if not device_profile:
            try:
                from alarm_playback.discovery import discover_all_connect_devices
                # Discover all devices
                all_devices = discover_all_connect_devices(timeout_s=3.0)
                # Use DeviceRegistry to extract friendly names (from getInfo, then TXT, then instance_name)
                from device_registry import DeviceRegistry
                device_registry = DeviceRegistry(alarm_config) if alarm_config else None
                
                # Normalize target name for comparison (case-insensitive, strip whitespace)
                target_normalized = target_device_name.lower().strip()
                
                for dev in all_devices:
                    # Get friendly name from device (priority: getInfo > TXT records > instance_name)
                    # This is fully generic - no device-specific patterns
                    dev_name = None
                    dev_instance = dev.instance_name or ""
                    
                    try:
                        if device_registry:
                            # This will call getInfo to get remoteName/displayName, or fallback to instance_name
                            dev_name = device_registry._extract_friendly_name(dev)
                    except Exception:
                        pass
                    
                    if not dev_name:
                        dev_name = dev_instance
                    
                    # Exact matching: compare normalized names (friendly name and instance_name)
                    # This is generic - works for any device type
                    dev_name_normalized = dev_name.lower().strip() if dev_name else ""
                    dev_instance_normalized = dev_instance.lower().strip() if dev_instance else ""
                    
                    # Match if target matches either the friendly name or instance name (exact match only)
                    if (dev_name_normalized == target_normalized or 
                        dev_instance_normalized == target_normalized):
                        # Create device profile using names from mDNS/getInfo discovery (fully generic)
                        device_profile = DeviceProfile(
                            name=dev_name,  # Friendly name from getInfo (or instance_name fallback)
                            instance_name=dev.instance_name,  # Instance name from mDNS for exact matching
                            spotify_device_names=[],  # Will be populated when device appears in Spotify
                            ip=dev.ip,
                            port=dev.port,
                            cpath=dev.cpath or "/spotifyconnect/zeroconf",
                            volume_preset=DEFAULT_VOLUME
                        )
                        break
                
                # If still no profile, create minimal one
                if not device_profile:
                    device_profile = DeviceProfile(
                        name=target_device_name,
                        volume_preset=DEFAULT_VOLUME
                    )
            except Exception as e:
                logger.error(f"Error during mDNS discovery: {e}")
                # Create a minimal profile that the orchestrator can use
                device_profile = DeviceProfile(
                    name=target_device_name,
                    volume_preset=DEFAULT_VOLUME
                )
        
        # Apply alarm-specific volume setting
        alarm_volume = alarm.get("volume", DEFAULT_VOLUME)
        device_profile.volume_preset = alarm_volume
        
        # Update device profile in config targets (case-insensitive match)
        found_in_targets = False
        for i, target in enumerate(alarm_config.targets):
            if (target.name or "").lower().strip() == target_lower:
                alarm_config.targets[i] = device_profile
                found_in_targets = True
                break
        
        # If not found in targets, add it
        if not found_in_targets:
            alarm_config.targets.append(device_profile)
            # Save the device profile permanently so it persists with instance_name
            try:
                import json
                device_data = {
                    "devices": [device.model_dump() for device in alarm_config.targets],
                    "last_updated": str(time.time())
                }
                devices_file = str(DEVICES_FILE)
                with open(devices_file, 'w') as f:
                    json.dump(device_data, f, indent=2)
            except Exception as e:
                logger.debug(f"Failed to save device profiles before alarm: {e}")

        # Update context URI in config
        alarm_config.context_uri = playlist_uri
        
        # Update shuffle setting
        alarm_shuffle = alarm.get("shuffle", False)
        alarm_config.shuffle = alarm_shuffle
        
        # Create playback engine
        engine = AlarmPlaybackEngine(alarm_config)
        
        # Execute full timeline
        metrics = engine.play_alarm(target_device_name)
        
        # Save device profiles after alarm execution to persist any learned Spotify device names
        try:
            import json
            device_data = {
                "devices": [device.model_dump() for device in alarm_config.targets],
                "last_updated": str(time.time())
            }
            devices_file = str(DEVICES_FILE)
            with open(devices_file, 'w') as f:
                json.dump(device_data, f, indent=2)
        except Exception as e:
            logger.debug(f"Failed to save device profiles after alarm: {e}")

        # Log results
        logger.info(
            "Alarm %s completed in %sms (branch=%s)",
            alarm_id,
            metrics.total_duration_ms,
            metrics.branch,
        )
        
        # Track metrics for monitoring
        try:
            from alarm_config import save_metrics, load_metrics
            existing_metrics = load_metrics()
            
            # Create metric entry
            metric_entry = {
                "alarm_id": alarm_id,
                "timestamp": time.time(),
                "device_name": target_device_name,
                "playlist_name": playlist_name,
                "metrics": metrics.to_dict(),
                "success": not metrics.branch or not metrics.branch.startswith("failed:"),
                "failure_reason": metrics.branch.split(":")[1] if metrics.branch and ":" in metrics.branch else None
            }
            
            existing_metrics.append(metric_entry)
            
            # Keep only last 100 metrics to prevent file from growing too large
            if len(existing_metrics) > 100:
                existing_metrics = existing_metrics[-100:]
            
            save_metrics(existing_metrics)
        except Exception:
            pass
        
        # Update last playback result for Play Now feedback
        success = not (metrics.branch and metrics.branch.startswith("failed:"))
        last_playback_result = {
            "alarm_id": alarm_id,
            "success": success,
            "message": f"Playback {'started' if success else 'failed'} ({metrics.branch or 'unknown'})",
            "timestamp": time.time(),
        }
        if not success and metrics.errors:
            last_playback_result["error"] = metrics.errors[-1].get("error", str(metrics.errors[-1]))

        if metrics.errors:
            logger.warning(f"Errors encountered: {len(metrics.errors)}")
            for error in metrics.errors:
                error_msg = error.get('error', 'Unknown error')
                error_phase = error.get('phase', 'unknown')
                logger.warning(f"  - {error_msg} (phase: {error_phase})")
                
                # Log helpful guidance for common errors
                if 'not_in_devices_by_deadline' in error_msg or 'manual authentication' in error_msg.lower():
                    logger.warning("  → TROUBLESHOOTING: Device may need manual authentication via Spotify app")
                    logger.warning(f"  → ACTION: Open Spotify app, select device '{target_device_name}', play a song")
        
            
    except RuntimeError as e:
        error_msg = str(e)
        alarm_id = alarm.get('id', 'unknown')

        if local_backup_settings.get("enabled") and alarm.get("fallback", False):
            logger.warning(f"Alarm {alarm_id} failed; trying Local backup fallback...")
            if _trigger_local_backup_fallback(alarm, error_msg):
                last_playback_result = {
                    "alarm_id": alarm_id,
                    "success": True,
                    "message": "Local fallback playback started",
                    "timestamp": time.time(),
                }
                logger.info(f"Local backup fallback succeeded for alarm {alarm_id}")
                return

        last_playback_result = {
            "alarm_id": alarm_id,
            "success": False,
            "message": error_msg,
            "timestamp": time.time(),
            "error": error_msg,
        }
        logger.error(f"Alarm playback failed for alarm {alarm_id}: {error_msg}")
        
        # Track failure metrics
        try:
            from alarm_config import save_metrics, load_metrics
            existing_metrics = load_metrics()
            
            # Extract failure reason from error message
            failure_reason = None
            if 'not_in_devices_by_deadline' in error_msg:
                failure_reason = "not_in_devices_by_deadline"
            elif 'no_mdns' in error_msg:
                failure_reason = "no_mdns"
            elif 'circuit_breaker' in error_msg:
                failure_reason = "circuit_breaker_open"
            
            metric_entry = {
                "alarm_id": alarm_id,
                "timestamp": time.time(),
                "device_name": target_device_name,
                "playlist_name": alarm.get('playlist_name', 'Unknown'),
                "metrics": {
                    "branch": f"failed:{failure_reason}" if failure_reason else "failed:unknown",
                    "total_duration_ms": None,
                    "error_count": 1,
                    "errors": [{"error": error_msg, "phase": "runtime_error", "timestamp": time.time()}]
                },
                "success": False,
                "failure_reason": failure_reason
            }
            
            existing_metrics.append(metric_entry)
            
            # Keep only last 100 metrics
            if len(existing_metrics) > 100:
                existing_metrics = existing_metrics[-100:]
            
            save_metrics(existing_metrics)
            
            # Log monitoring info for not_in_devices_by_deadline
            if failure_reason == "not_in_devices_by_deadline":
                logger.warning("=" * 60)
                logger.warning("MONITORING: not_in_devices_by_deadline failure detected")
                logger.warning(f"  Alarm ID: {alarm_id}")
                logger.warning(f"  Device: {target_device_name}")
                logger.warning(f"  Timestamp: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}")
                logger.warning("  This failure has been logged to metrics.json for tracking")
                logger.warning("=" * 60)
        except Exception:
            pass
        
        # Extract helpful guidance from error message
        if 'manual authentication' in error_msg.lower() or 'not_in_devices_by_deadline' in error_msg:
            logger.error("=" * 60)
            logger.error("TROUBLESHOOTING GUIDE:")
            logger.error(f"  Device '{target_device_name}' needs manual authentication.")
            logger.error("  Steps to fix:")
            logger.error("  1. Open Spotify app on your phone or computer")
            logger.error(f"  2. Look for '{target_device_name}' in available devices")
            logger.error("  3. Select it and play any song to authenticate")
            logger.error("  4. Wait a few seconds, then retry the alarm")
            logger.error("=" * 60)
    except Exception as e:
        target_device_name = alarm.get("device_name", DEFAULT_SPEAKER)
        last_playback_result = {
            "alarm_id": alarm_id,
            "success": False,
            "message": str(e),
            "timestamp": time.time(),
            "error": str(e),
        }
        # Try local backup fallback for any exception when alarm has fallback enabled
        if local_backup_settings.get("enabled") and alarm.get("fallback", False):
            logger.warning(f"Alarm {alarm_id} failed ({type(e).__name__}); trying Local backup fallback...")
            if _trigger_local_backup_fallback(alarm, str(e)):
                last_playback_result = {
                    "alarm_id": alarm_id,
                    "success": True,
                    "message": "Local fallback playback started",
                    "timestamp": time.time(),
                }
                logger.info(f"Local backup fallback succeeded for alarm {alarm_id}")
                return
        logger.error(f"Error running alarm {alarm_id}: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")

def prewarm_device(alarm: Dict[str, Any]) -> None:
    """Prewarm device 60 seconds before alarm time to wake it up."""
    try:
        target_device_name = alarm.get("device_name", DEFAULT_SPEAKER)
        
        device_profile = _reconcile_device_profile(target_device_name, timeout_s=2.0)
        if not device_profile:
            for profile in alarm_config.targets:
                if (profile.name or "").lower().strip() == target_device_name.lower().strip():
                    device_profile = profile
                    break

        wake_ip = None
        wake_port = 80
        wake_cpath = "/spotifyconnect/zeroconf"
        if device_profile:
            try:
                from device_registry import DeviceRegistry
                live = DeviceRegistry(alarm_config).discover_live_endpoint(device_profile, timeout_s=2.0)
                if live and live.is_complete and live.ip:
                    wake_ip = live.ip
                    wake_port = live.port or 80
                    wake_cpath = live.cpath or wake_cpath
                elif device_profile.ip:
                    wake_ip = device_profile.ip
                    wake_port = device_profile.port or 80
                    wake_cpath = device_profile.cpath or wake_cpath
            except Exception:
                if device_profile.ip:
                    wake_ip = device_profile.ip
                    wake_port = device_profile.port or 80
                    wake_cpath = device_profile.cpath or wake_cpath

        # Wake using live mDNS address (not stale cache)
        if wake_ip:
            try:
                from alarm_playback.fallback import _wake_device_via_ip
                _wake_device_via_ip(
                    wake_ip,
                    wake_port,
                    wake_cpath,
                    target_device_name
                )
            except Exception as e:
                logger.warning(f"Prewarm failed for {target_device_name}: {e}")
            
    except Exception as e:
        logger.error(f"Error during prewarm for alarm {alarm.get('id', 'unknown')}: {e}")

def execute_health_check():
    """Execute health check and handle notifications."""
    global health_check_settings
    
    try:
        logger.info("Executing scheduled health check...")
        results = run_health_check()
        
        # Update settings with last check results
        health_check_settings["last_check"] = results["timestamp"]
        health_check_settings["last_status"] = results["overall_status"]
        save_health_check_settings()
        
        # Send email if enabled and issues found
        has_issues = results["overall_status"] != "healthy" or len(results.get("issues", [])) > 0
        if has_issues:
            send_health_check_email(results)
        
        # Reschedule next health check
        schedule_health_check()
        
    except Exception as e:
        logger.error(f"Error executing health check: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")

def schedule_health_check():
    """Schedule health check job based on settings."""
    global scheduler, health_check_settings
    
    if not scheduler:
        return
    
    # Remove existing health check job
    try:
        scheduler.remove_job("health_check")
    except Exception:
        pass  # Job doesn't exist yet
    
    # Check if health checks are enabled
    if not health_check_settings.get("enabled", False):
        return
    
    interval_days = health_check_settings.get("interval_days", 3)
    time_str = health_check_settings.get("time", "09:00")
    
    try:
        # Parse time string (HH:MM)
        time_parts = time_str.split(":")
        if len(time_parts) != 2:
            logger.error(f"Invalid time format: {time_str}. Expected HH:MM")
            return
        
        hour = int(time_parts[0])
        minute = int(time_parts[1])
        
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            logger.error(f"Invalid time values: hour={hour}, minute={minute}")
            return
        
        # Calculate next run time
        now = datetime.now()
        target_time = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        
        # If target time is in the past today, start from tomorrow
        if target_time <= now:
            target_time += timedelta(days=1)
        
        # If we have a last_check, calculate from there
        last_check = health_check_settings.get("last_check")
        if last_check:
            last_check_dt = datetime.fromtimestamp(last_check)
            # Calculate next check from last check + interval
            next_from_last = last_check_dt + timedelta(days=interval_days)
            # Set time to configured time
            next_from_last = next_from_last.replace(hour=hour, minute=minute, second=0, microsecond=0)
            
            # Use whichever is later: next from last check or next from today
            if next_from_last > target_time:
                target_time = next_from_last
        
        # If target time is still in the past, add interval days
        if target_time <= now:
            target_time += timedelta(days=interval_days)
        
        # Schedule the job
        scheduler.add_job(
            execute_health_check,
            trigger='date',
            run_date=target_time,
            id="health_check",
            replace_existing=True
        )
        
        logger.info(f"Health check scheduled for {target_time.strftime('%Y-%m-%d %H:%M:%S')} (every {interval_days} days at {time_str})")
        
    except Exception as e:
        logger.error(f"Error scheduling health check: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")

def schedule_alarms():
    """Schedule all alarms using APScheduler with T-60 prewarm."""
    global scheduler
    
    scheduler_tz = os.getenv("TZ", "America/New_York")
    
    # Remove existing jobs
    if scheduler:
        scheduler.remove_all_jobs()
    
    scheduled_count = 0
    # Schedule each alarm
    for alarm in alarms:
        if not alarm.get('active', True):
            continue
        
        alarm_id = alarm['id']
        hour = int(alarm.get('hour', 0))
        minute = int(alarm.get('minute', 0))
        dow = alarm.get('dow', '')
        
        # Convert day of week to cron format (APScheduler uses ISO 8601: Monday=0, Sunday=6)
        dow_map = {'mon': '0', 'tue': '1', 'wed': '2', 'thu': '3', 'fri': '4', 'sat': '5', 'sun': '6'}
        day_of_week = ','.join([dow_map[d.strip().lower()] for d in dow.split(',') if d.strip().lower() in dow_map])
        
        # Validate that at least one day is specified
        if not day_of_week:
            logger.warning(f"Skipping alarm {alarm_id}: no valid days of week specified (dow='{dow}')")
            continue
        
        try:
            # Schedule T-60 prewarm (60 seconds before alarm)
            prewarm_minute = minute - 1
            prewarm_hour = hour
            if prewarm_minute < 0:
                prewarm_minute += 60
                prewarm_hour -= 1
                if prewarm_hour < 0:
                    prewarm_hour = 23
            
            prewarm_trigger = CronTrigger(
                hour=prewarm_hour, minute=prewarm_minute, day_of_week=day_of_week,
                timezone=scheduler_tz
            )
            scheduler.add_job(
                prewarm_device,
                trigger=prewarm_trigger,
                args=(alarm,),
                id=f"prewarm_{alarm_id}",
                replace_existing=True,
                misfire_grace_time=3600,
                coalesce=True
            )
            
            # Schedule alarm start (CronTrigger does not inherit scheduler timezone - must pass explicitly)
            trigger = CronTrigger(
                hour=hour, minute=minute, day_of_week=day_of_week,
                timezone=scheduler_tz
            )
            scheduler.add_job(
                run_alarm,
                trigger=trigger,
                args=(alarm,),
                id=f"alarm_{alarm_id}",
                replace_existing=True,
                misfire_grace_time=3600,  # Allow up to 1h late (app was down) before skipping
                coalesce=True
            )
            logger.info(f"Scheduled alarm {alarm_id} for {hour:02d}:{minute:02d} days={day_of_week}")
            scheduled_count += 1
            
            # Schedule alarm stop if stop time is set
            stop_hour = alarm.get('stop_hour')
            stop_minute = alarm.get('stop_minute')
            if stop_hour is not None and stop_minute is not None:
                stop_trigger = CronTrigger(
                    hour=int(stop_hour), minute=int(stop_minute), day_of_week=day_of_week,
                    timezone=scheduler_tz
                )
                scheduler.add_job(
                    stop_alarm_playback,
                    trigger=stop_trigger,
                    args=(alarm_id,),
                    id=f"stop_{alarm_id}",
                    replace_existing=True,
                    misfire_grace_time=3600,
                    coalesce=True
                )
        except Exception as e:
            logger.error(f"Failed to schedule alarm {alarm_id}: {e}", exc_info=True)
    
    if scheduled_count > 0:
        logger.info(f"Scheduled {scheduled_count} alarm(s) (timezone={scheduler_tz})")

def stop_alarm_playback(alarm_id: str):
    """Stop playback for a specific alarm."""
    logger.info(f"Stop time reached for alarm {alarm_id}, stopping playback")
    
    # Stop regular Spotify playback
    sp = get_spotify_client()
    if sp:
        try:
            _retry_spotify_api(lambda c: c.pause_playback(), max_retries=2)
            logger.info(f"Successfully paused Spotify playback for alarm {alarm_id}")
        except spotipy.SpotifyException as e:
            if e.http_status == 404 or "NO_ACTIVE_DEVICE" in str(e):
                pass
            elif e.http_status == 401:
                logger.warning(f"401 Unauthorized pausing playback for alarm {alarm_id} - token may be expired")
                _reset_spotify_client_on_401()
            else:
                logger.error(f"Failed to pause Spotify playback for alarm {alarm_id}: {e}")
        except Exception as e:
            logger.error(f"Failed to pause Spotify playback for alarm {alarm_id}: {e}")

    # Stop local AirPlay bridge fallback if active
    try:
        _stop_airplay_bridge()
        logger.info(f"Stopped AirPlay bridge fallback for alarm {alarm_id}")
    except Exception as e:
        logger.error(f"Failed to stop AirPlay bridge for alarm {alarm_id}: {e}")
    
    logger.info(f"Removed alarm {alarm_id} from active playback tracking")

def background_device_registration():
    """Background task to register devices when not detected in Spotify (generic for all devices)."""
    global alarm_config
    
    while running:
        try:
            if not alarm_config:
                time.sleep(60)
                continue
            
            # Check all devices in targets (generic for all speakers)
            sp = get_spotify_client()
            if sp and alarm_config.targets:
                try:
                    devices = _retry_spotify_api(lambda c: c.devices(), max_retries=2) or {}
                except (EOFError, spotipy.SpotifyException) as e:
                    if isinstance(e, spotipy.SpotifyException) and e.http_status == 401:
                        logger.warning("401 Unauthorized checking Spotify devices - token may be expired")
                        _reset_spotify_client_on_401()
                    continue
                except Exception as e:
                    logger.warning(f"Spotify devices fetch failed in registration thread: {e}")
                    continue
                try:
                    
                    # Check each device in targets
                    for device in alarm_config.targets:
                        if not device.ip:
                            continue
                            
                        device_found = any(
                            device.name.upper() in d['name'].upper()
                            or d['name'].upper() in device.name.upper()
                            for d in devices.get('devices', [])
                            if not d.get('is_restricted')
                        )
                        
                        if not device_found:
                            try:
                                from alarm_playback.fallback import _mdns_auth_user_registration
                                _mdns_auth_user_registration(device.ip, device.name)
                            except Exception as e:
                                logger.debug(f"mDNS auth registration failed for {device.name}: {e}")
                            
                except Exception as e:
                    logger.warning(f"Device registration loop error: {e}")
            
            time.sleep(60)  # Check every minute
            
        except Exception as e:
            logger.error(f"Error in background device registration: {e}")
            time.sleep(60)


def background_spotify_token_refresh():
    """Proactively refresh Spotify token every 30 min to avoid expiry during idle (tokens expire in ~1h)."""
    TOKEN_REFRESH_INTERVAL = 1800  # 30 minutes - refresh well before 1h expiry
    INITIAL_DELAY = 180  # 3 min - warm token sooner after startup/restart
    first_run = True
    while running:
        try:
            time.sleep(INITIAL_DELAY if first_run else TOKEN_REFRESH_INTERVAL)
            first_run = False
            # Explicitly refresh and persist token (preserves refresh_token; refreshes 5 min before expiry)
            try:
                if refresh_token_if_needed():
                    logger.debug("Spotify token proactively refreshed and saved")
            except Exception as e:
                logger.debug(f"Proactive token refresh skipped: {e}")
            # Validate with a light API call; recover on 401
            sp = get_spotify_client()
            if sp:
                try:
                    _retry_spotify_api(lambda c: c.current_user(), max_retries=2)
                except (EOFError, spotipy.SpotifyException) as e:
                    if isinstance(e, spotipy.SpotifyException) and e.http_status == 401:
                        _reset_spotify_client_on_401()
        except Exception as e:
            logger.debug(f"Proactive token refresh skipped: {e}")


def background_cache_refresh():
    """Refresh device cache in background every 300s to keep it warm."""
    global device_cache, device_cache_timestamp, alarm_config, running, friendly_name_cache
    
    first_run = True
    while running:
        try:
            if not first_run:
                time.sleep(300)  # Wait 300 seconds between refreshes
            first_run = False
            
            # Skip if cache is still fresh (within 600s = 10 minutes)
            if device_cache_timestamp and (time.time() - device_cache_timestamp) < 600:
                continue
            
            # Skip if alarm_config not initialized
            if not alarm_config:
                continue
            
            # Call the cache refresh logic synchronously
            try:
                from alarm_playback.zeroconf_client import check_device_health
                from alarm_playback.discovery import discover_all_connect_devices
                from device_registry import DeviceRegistry

                device_registry = DeviceRegistry(alarm_config)
                devices_list = []
                device_names_seen = set()

                # Add devices from config - refresh names from getInfo (with caching)
                if alarm_config.targets:
                    current_time = time.time()
                    for device in alarm_config.targets:
                        # mDNS-first: correct stale devices.json before probing stored IP
                        try:
                            old_cache_key = (device.ip, device.port)
                            if device_registry.reconcile_profile_network(device, timeout_s=1.5):
                                friendly_name_cache.pop(old_cache_key, None)
                                _sync_local_backup_ip_for_profile(device)
                        except Exception as e:
                            logger.debug(f"Network reconcile failed for {device.name}: {e}")

                        # Check friendly name cache first
                        cache_key = (device.ip, device.port)
                        fresh_name = device.name  # Default to saved name

                        # Use cached friendly name if available and fresh
                        if cache_key in friendly_name_cache:
                            cached_name, cached_time = friendly_name_cache[cache_key]
                            if (current_time - cached_time) < friendly_name_cache_ttl:
                                fresh_name = cached_name
                            else:
                                # Cache expired, remove it
                                del friendly_name_cache[cache_key]

                        # Only call getInfo if not cached or cache expired
                        if cache_key not in friendly_name_cache:
                            try:
                                from alarm_playback.discovery import DiscoveryResult
                                discovery_result = DiscoveryResult(
                                    instance_name=device.name,
                                    ip=device.ip,
                                    port=device.port,
                                    cpath=device.cpath,
                                    txt_records={}
                                )
                                fresh_name = device_registry._extract_friendly_name(discovery_result)
                                if not fresh_name:
                                    fresh_name = device.name
                                else:
                                    # Cache the friendly name
                                    friendly_name_cache[cache_key] = (fresh_name, current_time)
                                
                                # If we got a better name from getInfo, update the saved device profile
                                if fresh_name != device.name:
                                    try:
                                        # Update the device profile with the fresh name
                                        device.name = fresh_name
                                        device_data = {
                                            "devices": [device.model_dump() for device in alarm_config.targets],
                                            "last_updated": str(time.time())
                                        }
                                        with open(DEVICES_FILE, 'w') as f:
                                            json.dump(device_data, f, indent=2)
                                    except Exception as e:
                                        logger.debug(f"Failed to save device profile: {e}")
                            except Exception as e:
                                logger.debug(f"getInfo/extract failed for {device.name}: {e}")
                                fresh_name = device.name  # Fallback to saved name
                        
                        # Health check on reconciled address
                        health_info = check_device_health(device.ip, device.port, device.cpath, timeout_s=1.0)
                        if not health_info.get("responding"):
                            try:
                                if device_registry.reconcile_profile_network(device, timeout_s=2.0):
                                    _sync_local_backup_ip_for_profile(device)
                                    health_info = check_device_health(
                                        device.ip, device.port, device.cpath, timeout_s=1.0
                                    )
                            except Exception as e:
                                logger.debug(f"Retry reconcile after health fail for {device.name}: {e}")
                        devices_list.append({
                            "name": fresh_name,  # Use fresh name from getInfo
                            "ip": device.ip,
                            "port": device.port,
                            "cpath": device.cpath,
                            "is_online": health_info['responding'],
                            "last_seen": time.time() if health_info['responding'] else None,
                            "response_time_ms": health_info.get('response_time_ms'),
                            "error": health_info.get('error')
                        })
                        device_names_seen.add(fresh_name)
                
                # Add mDNS devices - use DeviceRegistry to get names from device properties (getInfo with caching)
                # Only do full discovery every 15 minutes to reduce network load
                current_time = time.time()
                last_discovery_time = getattr(background_cache_refresh, '_last_full_discovery', 0)
                discovery_interval = 900  # 15 minutes
                
                mdns_devices = []
                if (current_time - last_discovery_time) >= discovery_interval:
                    mdns_devices = discover_all_connect_devices(1.0)
                    background_cache_refresh._last_full_discovery = current_time
                
                for dev in mdns_devices:
                    # Check friendly name cache first
                    cache_key = (dev.ip, dev.port)
                    dev_name = None
                    
                    # Use cached friendly name if available and fresh
                    if cache_key in friendly_name_cache:
                        cached_name, cached_time = friendly_name_cache[cache_key]
                        if (current_time - cached_time) < friendly_name_cache_ttl:
                            dev_name = cached_name
                    
                    # Only call getInfo if not cached
                    if not dev_name:
                        try:
                            if device_registry:
                                dev_name = device_registry._extract_friendly_name(dev)
                                if dev_name:
                                    # Cache the friendly name
                                    friendly_name_cache[cache_key] = (dev_name, current_time)
                                else:
                                    logger.info(f"_extract_friendly_name returned None for {dev.instance_name} ({dev.ip}:{dev.port})")
                        except Exception as e:
                            logger.warning(f"Error extracting friendly name for {dev.instance_name}: {e}")
                    
                    # Fallback to instance_name if extraction failed
                    if not dev_name:
                        dev_name = dev.instance_name or f"Device at {dev.ip}"
                    
                    if dev_name not in device_names_seen and dev.ip and dev.port:
                        for stored in alarm_config.targets:
                            try:
                                if device_registry.profile_matches_discovery(stored, dev, dev_name):
                                    if device_registry.sync_profile_from_discovery(stored, dev):
                                        device_registry._persist_profiles()
                                        _sync_local_backup_ip_for_profile(stored)
                            except Exception:
                                pass

                        health_info = check_device_health(dev.ip, dev.port, dev.cpath or "/", timeout_s=1.0)
                        devices_list.append({
                            "name": dev_name,
                            "ip": dev.ip,
                            "port": dev.port,
                            "cpath": dev.cpath,
                            "is_online": health_info['responding'],
                            "last_seen": time.time() if health_info['responding'] else None,
                            "response_time_ms": health_info.get('response_time_ms'),
                            "error": health_info.get('error')
                        })
                        device_names_seen.add(dev_name)
                
                # Add Spotify devices
                sp = get_spotify_client()
                if sp:
                    try:
                        spotify_devices = _retry_spotify_api(
                            lambda c: c.devices(), max_retries=2
                        ) or {}
                        for dev in spotify_devices.get('devices', []):
                            if dev.get('is_restricted'):
                                continue
                            dev_name = dev.get('name', 'Unknown')
                            if dev_name not in device_names_seen:
                                devices_list.append({
                                    "name": dev_name,
                                    "ip": None,
                                    "port": None,
                                    "cpath": None,
                                    "is_online": dev.get('is_active', False),
                                    "last_seen": time.time() if dev.get('is_active', False) else None,
                                    "response_time_ms": None,
                                    "error": None if dev.get('is_active', False) else "Device inactive"
                                })
                                device_names_seen.add(dev_name)
                    except (EOFError, spotipy.SpotifyException) as e:
                        if isinstance(e, spotipy.SpotifyException) and e.http_status == 401:
                            logger.warning("401 Unauthorized getting Spotify devices - token may be expired")
                            _reset_spotify_client_on_401()
                    except Exception:
                        pass
                
                # Update cache
                device_cache = {
                    "total_devices": len(devices_list),
                    "online_devices": sum(1 for d in devices_list if d['is_online']),
                    "offline_devices": len(devices_list) - sum(1 for d in devices_list if d['is_online']),
                    "devices": devices_list
                }
                device_cache_timestamp = time.time()
                
            except Exception as e:
                logger.error(f"Error refreshing cache: {e}")
            
        except Exception as e:
            logger.error(f"Error in background cache refresh: {e}")
            time.sleep(120)

@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    """Serve favicon as .ico (browsers default to this)."""
    favicon_path = STATIC_DIR / "favicon.svg"
    if favicon_path.exists():
        return FileResponse(
            str(favicon_path.resolve()),
            media_type="image/svg+xml",
            headers={
                "Cache-Control": "public, max-age=86400"
            }
        )
    raise HTTPException(status_code=404)

@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """Main page."""
    global spotify  # Declare global at function level
    load_data()  # Always serve fresh alarms from disk (fixes fallback display after create)
    
    # Check for callback parameters
    connected = request.query_params.get("connected")
    error = request.query_params.get("error")
    auth_error_msg = _auth_error_message(error, None) if error else None
    
    # Check Spotify connection status (network/token work off the event loop)
    sp = await asyncio.to_thread(get_spotify_client)
    is_connected = sp is not None
    
    if not is_connected:
        return templates.TemplateResponse("index.html", {
            "request": request,
            "alarms": alarms,
            "playlists": [],
            "devices": [],
            "default_speaker": DEFAULT_SPEAKER,
            "default_volume": DEFAULT_VOLUME,
            "default_shuffle": DEFAULT_SHUFFLE,
            "spotify_connected": False,
            "spotify_auth_url": SPOTIFY_CONNECT_PATH,
            "auth_error": auth_error_msg,
            "auth_success": connected,
        })

    playlists = []
    try:
        global playlist_cache, playlist_cache_timestamp
        if playlist_cache and playlist_cache_timestamp and (time.time() - playlist_cache_timestamp) < playlist_cache_ttl:
            playlists = playlist_cache
        else:
            if not sp:
                logger.warning("Cannot fetch playlists: Spotify client is not available. Token may be missing or invalid.")
            else:
                try:
                    playlists = await asyncio.to_thread(playlists_for_web)
                    playlist_cache = playlists
                    playlist_cache_timestamp = time.time()
                except EOFError as e:
                    logger.error(f"EOFError getting playlists (interactive auth attempted during API call): {e}")
                    _reset_spotify_client()
                    playlists = []
                except spotipy.SpotifyException as e:
                    if e.http_status == 401:
                        logger.error("401 Unauthorized getting playlists - token expired or invalid")
                        _reset_spotify_client_on_401()
                    else:
                        logger.error(f"Spotify API error getting playlists (HTTP {e.http_status}): {e}")
                    playlists = []
                except Exception as e:
                    logger.error(f"Unexpected error getting playlists: {e}")
                    playlists = []
    except EOFError as e:
        logger.error(f"EOFError getting playlists (interactive auth attempted): {e}")
        # Reset the global spotify client to force re-authentication
        _reset_spotify_client()
        playlists = []
    except Exception as e:
        logger.error(f"Error getting playlists: {e}")
        # Log additional context for error diagnosis
        if not sp:
            logger.error("  Spotify client is None - authentication may be required")
        elif not _validate_token_file():
            logger.error("  Token file is missing, empty, or invalid - re-authentication required")
    
    # Get all devices from cache (fast - no mDNS on every page load)
    all_devices = []
    try:
        global device_cache, device_cache_timestamp, device_cache_ttl
        
        # Use cached devices (includes all mDNS + Spotify devices)
        if device_cache and device_cache_timestamp and (time.time() - device_cache_timestamp) < device_cache_ttl:
            # Use cached data
            all_devices = [{
                "name": d["name"],
                "ip": d["ip"],
                "is_online": d["is_online"]
            } for d in device_cache.get("devices", [])]
        else:
            # No cache - fetch all devices directly
            try:
                # Get mDNS devices
                from alarm_playback.discovery import discover_all_connect_devices
                loop = asyncio.get_event_loop()
                # Use await to get the result from executor
                mdn_result = await loop.run_in_executor(None, discover_all_connect_devices, 1.0)
                
                mdn_device_names = set()
                for device in mdn_result:
                    # DiscoveryResult doesn't have is_online, check via health check
                    from alarm_playback.zeroconf_client import check_device_health
                    health_info = check_device_health(device.ip, device.port, device.cpath or "/", timeout_s=1.0)
                    
                    # Use DeviceRegistry to get name from device properties (getInfo)
                    device_name = None
                    try:
                        if alarm_config:
                            from device_registry import DeviceRegistry
                            device_registry = DeviceRegistry(alarm_config)
                            device_name = device_registry._extract_friendly_name(device)
                    except Exception:
                        pass
                    
                    # Fallback to instance_name if extraction failed
                    if not device_name:
                        device_name = device.instance_name or (
                            f"Device at {device.ip}" if device.ip else "Unknown device"
                        )
                    
                    all_devices.append({
                        "name": device_name,
                        "ip": device.ip,
                        "is_online": health_info['responding']
                    })
                    mdn_device_names.add(device_name.upper())
                
                # Get Spotify devices (not already found via mDNS)
                if sp:
                    try:
                        devices_response = _retry_spotify_api(lambda c: c.devices(), max_retries=2)
                        for dev in (devices_response or {}).get('devices', []):
                            if dev.get('is_restricted'):
                                continue
                            dev_name = dev.get('name', 'Unknown')
                            if dev_name.upper() not in mdn_device_names:
                                all_devices.append({
                                    "name": dev_name,
                                    "ip": None,
                                    "is_online": dev.get('is_active', False)
                                })
                    except (EOFError, spotipy.SpotifyException) as e:
                        if isinstance(e, spotipy.SpotifyException) and e.http_status == 401:
                            logger.warning("401 Unauthorized getting Spotify devices - token may be expired")
                            _reset_spotify_client_on_401()
                    except Exception:
                        pass
            except Exception as e:
                logger.error(f"Error getting devices: {e}")
                all_devices = []
    except Exception as e:
        logger.error(f"Error getting devices: {e}")
        all_devices = []
        
    # Get health check status for UI
    load_health_check_settings()
    
    last_status = health_check_settings.get("last_status")
    health_check_status = {
        "last_status": last_status,
        "last_check": health_check_settings.get("last_check"),
        "has_issues": last_status != "healthy" if last_status else False
    }
    
    return templates.TemplateResponse("index.html", {
        "request": request,
        "alarms": alarms,
        "playlists": playlists,
        "devices": all_devices,
        "default_speaker": DEFAULT_SPEAKER,
        "default_volume": DEFAULT_VOLUME,
        "default_shuffle": DEFAULT_SHUFFLE,
        "spotify_connected": True,
        "spotify_auth_url": None,
        "health_check_status": health_check_status,
        "local_backup_settings": local_backup_settings
    })

@app.get("/api/playlists")
async def get_playlists():
    """Get all Spotify playlists."""
    global spotify  # Declare global at function level
    
    try:
        sp = get_spotify_client()
        if not sp:
            # Provide detailed error message based on token file state
            if not TOKEN_FILE.exists():
                error_detail = "Spotify token file not found. Please authenticate with Spotify."
            elif TOKEN_FILE.stat().st_size == 0:
                error_detail = "Spotify token file is empty. Please re-authenticate with Spotify."
            elif not _validate_token_file():
                error_detail = "Spotify token file is invalid or corrupted. Please re-authenticate with Spotify."
            else:
                error_detail = "Not authenticated with Spotify. Please authenticate to access playlists."
            logger.warning(f"Failed to get Spotify client for playlists: {error_detail}")
            raise HTTPException(status_code=401, detail=error_detail)
        
        try:
            return {"playlists": get_api_wrapper().get_playlists()}
        except EOFError as e:
            logger.error(f"EOFError getting playlists (interactive auth attempted during API call): {e}")
            _reset_spotify_client()
            raise HTTPException(status_code=401, detail="Spotify authentication required. Please re-authenticate.")
        except spotipy.SpotifyException as e:
            if e.http_status == 401:
                logger.error("401 Unauthorized getting playlists - token expired or invalid")
                _reset_spotify_client_on_401()
                raise HTTPException(status_code=401, detail="Spotify authentication expired. Please re-authenticate.")
            elif e.http_status == 429:
                logger.error("Rate limit exceeded getting playlists")
                raise HTTPException(status_code=429, detail="Spotify API rate limit exceeded. Please try again later.")
            else:
                logger.error(f"Spotify API error getting playlists (HTTP {e.http_status}): {e}")
                raise HTTPException(status_code=500, detail=f"Spotify API error: {str(e)}")
    except HTTPException:
        # Re-raise HTTP exceptions (like 401) as-is
        raise
    except EOFError as e:
        logger.error(f"EOFError getting playlists (interactive auth attempted): {e}")
        # Reset the global spotify client to force re-authentication
        _reset_spotify_client()
        raise HTTPException(status_code=401, detail="Spotify authentication required. Please re-authenticate.")
    except Exception as e:
        logger.error(f"Error getting playlists: {e}")
        # Log additional context for error diagnosis
        if not _validate_token_file():
            logger.error("  Token file validation failed - this may be the root cause")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/spotify/devices")
async def get_spotify_devices():
    """Get all available Spotify Connect devices."""
    try:
        sp = get_spotify_client()
        if not sp:
            raise HTTPException(status_code=401, detail="Not authenticated with Spotify. Please connect your Spotify account.")
        
        # Use retry mechanism for API call
        devices = _retry_spotify_api(lambda c: c.devices()) or {}
        return {"devices": devices.get('devices', [])}
    except EOFError as e:
        logger.error(f"EOFError getting Spotify devices: {e}")
        _reset_spotify_client()
        raise HTTPException(status_code=401, detail="Spotify authentication required. Please re-authenticate.")
    except spotipy.SpotifyException as e:
        if e.http_status == 401:
            logger.error("401 Unauthorized getting Spotify devices - token expired or invalid")
            _reset_spotify_client_on_401()
            raise HTTPException(status_code=401, detail="Spotify authentication expired. Please re-authenticate.")
        elif e.http_status == 429:
            logger.error("Rate limit exceeded getting Spotify devices")
            raise HTTPException(status_code=429, detail="Spotify API rate limit exceeded. Please try again later.")
        else:
            logger.error(f"Spotify API error getting devices (HTTP {e.http_status}): {e}")
            raise HTTPException(status_code=500, detail=f"Spotify API error: {str(e)}")
    except Exception as e:
        logger.error(f"Unexpected error getting Spotify devices: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get Spotify devices: {str(e)}")

@app.get("/api/devices")
async def get_devices():
    """Get all discovered devices (online and offline)."""
    try:
        from alarm_playback.zeroconf_client import check_device_health
        import time
        
        global device_cache, device_cache_timestamp, device_cache_ttl
        
        if not alarm_config:
            return {"error": "Alarm config not initialized"}
        
        # Check cache first
        if device_cache and device_cache_timestamp and (time.time() - device_cache_timestamp) < device_cache_ttl:
            return device_cache
        
        # Get devices from config AND Spotify
        devices_list = []
        device_names_seen = set()
        
        from device_registry import DeviceRegistry
        device_registry = DeviceRegistry(alarm_config)

        # Stored profiles: mDNS-first reconcile, then health check on corrected address
        if alarm_config.targets:
            for device in alarm_config.targets:
                try:
                    device_registry.reconcile_profile_network(device, timeout_s=1.5)
                    _sync_local_backup_ip_for_profile(device)
                except Exception as e:
                    logger.debug("Reconcile failed for %s: %s", device.name, e)

                fresh_name = device.name
                try:
                    from alarm_playback.discovery import DiscoveryResult
                    discovery_result = DiscoveryResult(
                        instance_name=device.instance_name or device.name,
                        ip=device.ip,
                        port=device.port,
                        cpath=device.cpath,
                        txt_records={},
                    )
                    extracted = device_registry._extract_friendly_name(discovery_result)
                    if extracted:
                        fresh_name = extracted
                        if extracted != device.name:
                            device.name = extracted
                            _save_device_profiles()
                except Exception:
                    pass

                health_info = check_device_health(
                    device.ip,
                    device.port,
                    device.cpath,
                    timeout_s=1.0,
                )
                if not health_info.get("responding"):
                    try:
                        if device_registry.reconcile_profile_network(device, timeout_s=2.0):
                            _sync_local_backup_ip_for_profile(device)
                            health_info = check_device_health(
                                device.ip, device.port, device.cpath, timeout_s=1.0
                            )
                    except Exception:
                        pass

                devices_list.append({
                    "name": fresh_name,
                    "ip": device.ip,
                    "port": device.port,
                    "cpath": device.cpath,
                    "is_online": health_info['responding'],
                    "last_seen": time.time() if health_info['responding'] else None,
                    "response_time_ms": health_info.get('response_time_ms'),
                    "error": health_info.get('error')
                })
                device_names_seen.add(fresh_name)
                if device.instance_name:
                    device_names_seen.add(device.instance_name)
        
        # Then, discover devices via mDNS (run in thread to avoid blocking async event loop)
        try:
            from alarm_playback.discovery import discover_all_connect_devices
            import asyncio
            
            # Run in thread pool executor to avoid blocking async event loop
            loop = asyncio.get_event_loop()
            mdns_devices = await loop.run_in_executor(None, discover_all_connect_devices, 2.0)  # Reduced from 5.0 to 2.0
            # Use DeviceRegistry to get names from device properties (getInfo)
            for dev in mdns_devices:
                dev_name = None
                try:
                    dev_name = device_registry._extract_friendly_name(dev)
                except Exception as e:
                    logger.error(f"Error extracting friendly name for {dev.instance_name}: {e}")

                if not dev_name:
                    dev_name = dev.instance_name or f"Device at {dev.ip}"

                if any(
                    device_registry.profile_matches_discovery(p, dev, dev_name)
                    for p in alarm_config.targets
                ):
                    continue

                if dev_name not in device_names_seen:
                    # Check if device is online (skip health check for cached results)
                    if dev.ip and dev.port:
                        health_info = check_device_health(
                            dev.ip, dev.port, dev.cpath or "/", timeout_s=1.0  # Increased timeout for slower devices
                        )
                        devices_list.append({
                            "name": dev_name,
                            "ip": dev.ip,
                            "port": dev.port,
                            "cpath": dev.cpath,
                            "is_online": health_info['responding'],
                            "last_seen": time.time() if health_info['responding'] else None,
                            "response_time_ms": health_info.get('response_time_ms'),
                            "error": health_info.get('error')
                        })
                        device_names_seen.add(dev_name)
        except Exception as e:
            logger.warning(f"Failed to get mDNS devices: {e}")
        
        # Finally, add Spotify devices as additional devices
        try:
            sp = get_spotify_client()
            if sp:
                try:
                    spotify_devices = _retry_spotify_api(
                        lambda c: c.devices(), max_retries=2
                    ) or {}
                    for dev in spotify_devices.get('devices', []):
                        if dev.get('is_restricted'):
                            continue
                        dev_name = dev.get('name', 'Unknown')
                        # Only add if not already in list from config or mDNS
                        if dev_name not in device_names_seen:
                            devices_list.append({
                                "name": dev_name,
                                "ip": None,
                                "port": None,
                                "cpath": None,
                                "is_online": dev.get('is_active', False),
                                "last_seen": time.time() if dev.get('is_active', False) else None,
                                "response_time_ms": None,
                                "error": None if dev.get('is_active', False) else "Device inactive"
                            })
                            device_names_seen.add(dev_name)
                except (EOFError, spotipy.SpotifyException) as e:
                    if isinstance(e, spotipy.SpotifyException) and e.http_status == 401:
                        logger.warning("401 Unauthorized getting Spotify devices - token may be expired")
                        _reset_spotify_client_on_401()
                except Exception:
                    pass
        except Exception:
            pass
        
        # Calculate counts
        total_devices = len(devices_list)
        online_devices = sum(1 for d in devices_list if d['is_online'])
        offline_devices = total_devices - online_devices
        
        result = {
            "total_devices": total_devices,
            "online_devices": online_devices,
            "offline_devices": offline_devices,
            "devices": devices_list
        }
        
        # Update cache (this will use fresh friendly names from getInfo)
        device_cache = result
        device_cache_timestamp = time.time()
        
        return result
        
    except Exception as e:
        logger.error(f"Error getting devices: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        return {"total_devices": 0, "online_devices": 0, "offline_devices": 0, "devices": []}

@app.post("/api/devices/refresh")
async def refresh_devices():
    """Force refresh of device discovery."""
    try:
        from device_registry import DeviceRegistry
        
        if not alarm_config:
            return {"error": "Alarm config not initialized"}
        
        # Clear the device cache to force fresh discovery
        global device_cache, device_cache_timestamp
        device_cache = None
        device_cache_timestamp = None
        logger.info("Cleared device cache - forcing fresh discovery")
        
        registry = DeviceRegistry(alarm_config)
        updated = registry.reconcile_all_profiles(timeout_s=2.0)
        for profile in alarm_config.targets:
            _sync_local_backup_ip_for_profile(profile)
        registry.discover_devices(force_refresh=True)

        return {
            "status": "success",
            "message": "Devices refreshed and cache cleared",
            "profiles_reconciled": updated,
        }
    except Exception as e:
        logger.error(f"Error refreshing devices: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/disconnect")
async def disconnect_spotify():
    """Disconnect from Spotify by deleting token."""
    try:
        if TOKEN_FILE.exists():
            TOKEN_FILE.unlink()
        for pending_name in (".oauth_pending", ".pkce_verifier"):
            pending = TOKEN_FILE.parent / (TOKEN_FILE.name + pending_name)
            if pending.exists():
                pending.unlink()

        reset_spotify_all()
        _reset_spotify_client()

        logger.info("Spotify disconnected")
        return {"status": "success", "message": "Disconnected from Spotify"}
    except Exception as e:
        logger.error(f"Error disconnecting Spotify: {e}")
        raise HTTPException(status_code=500, detail="Failed to disconnect")

@app.get("/api/settings/health-check")
async def get_health_check_settings():
    """Get health check settings."""
    global health_check_settings
    
    # Return settings - password field always empty for security
    safe_settings = health_check_settings.copy()
    if "email" in safe_settings:
        safe_settings["email"] = safe_settings["email"].copy()
        # Indicate if password exists (for UI to show masked version) but don't send actual password
        password_value = safe_settings["email"].get("gmail_app_password", "")
        safe_settings["email"]["has_password"] = bool(password_value and password_value.strip())
        safe_settings["email"]["gmail_app_password"] = ""  # Never return password
    
    # Calculate next check time if scheduled
    next_check = None
    if scheduler and health_check_settings.get("enabled", False):
        try:
            job = scheduler.get_job("health_check")
            if job and job.next_run_time:
                next_check = job.next_run_time.timestamp()
        except Exception:
            pass
    
    safe_settings["next_check"] = next_check
    
    return safe_settings

@app.post("/api/settings/health-check")
async def update_health_check_settings(request: Request):
    """Update health check settings."""
    global health_check_settings
    
    try:
        data = await request.json()
        
        # Validate and update settings
        if "enabled" in data:
            health_check_settings["enabled"] = bool(data["enabled"])
        
        if "interval_days" in data:
            interval = int(data["interval_days"])
            if interval < 1:
                raise HTTPException(status_code=400, detail="Interval must be at least 1 day")
            health_check_settings["interval_days"] = interval
        
        if "time" in data:
            time_str = data["time"].strip()
            # Validate time format (HH:MM)
            try:
                time_parts = time_str.split(":")
                if len(time_parts) != 2:
                    raise ValueError("Invalid time format")
                hour = int(time_parts[0])
                minute = int(time_parts[1])
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    raise ValueError("Invalid time values")
                health_check_settings["time"] = time_str
            except (ValueError, IndexError):
                raise HTTPException(status_code=400, detail=f"Invalid time format: {time_str}. Expected HH:MM")
        
        if "email" in data:
            email_data = data["email"]
            
            # Ensure email dict exists
            if "email" not in health_check_settings:
                health_check_settings["email"] = {
                    "enabled": False,
                    "recipient": "",
                    "gmail_app_password": ""
                }
            if "enabled" in email_data:
                health_check_settings["email"]["enabled"] = bool(email_data["enabled"])
            if "recipient" in email_data:
                recipient = email_data["recipient"]
                # Basic email validation
                if recipient and "@" not in recipient:
                    raise HTTPException(status_code=400, detail="Invalid email address format")
                health_check_settings["email"]["recipient"] = recipient
            if "gmail_app_password" in email_data:
                password = email_data["gmail_app_password"]
                if password:
                    health_check_settings["email"]["gmail_app_password"] = str(password)
        
        # Save settings
        try:
            save_health_check_settings()
        except Exception as save_error:
            logger.error(f"Error saving health check settings to file: {save_error}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise HTTPException(status_code=500, detail=f"Failed to save settings to file: {str(save_error)}")
        
        # Reschedule health check
        try:
            schedule_health_check()
        except Exception as schedule_error:
            logger.warning(f"Error rescheduling health check (settings saved): {schedule_error}")
            # Don't fail the request if scheduling fails - settings are saved
        
        logger.info("Health check settings updated")
        return {"status": "success", "message": "Settings updated"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating health check settings: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Failed to update settings: {str(e)}")

@app.post("/api/settings/health-check/test")
async def test_health_check():
    """Run health check immediately (test mode)."""
    try:
        results = run_health_check()
        
        global health_check_settings
        health_check_settings["last_check"] = results["timestamp"]
        health_check_settings["last_status"] = results["overall_status"]
        
        try:
            save_health_check_settings()
        except Exception as save_error:
            logger.error(f"Failed to save health check results: {save_error}")
            logger.error(f"Traceback: {traceback.format_exc()}")
        
        overall_status = results.get("overall_status", "unknown")
        issues_list = results.get("issues", [])
        has_issues = overall_status != "healthy" or len(issues_list) > 0
        
        if has_issues:
            send_health_check_email(results)
        return {
            "status": "success",
            "results": results
        }
    except Exception as e:
        logger.error(f"Error running test health check: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Failed to run health check: {str(e)}")


@app.get("/api/settings/local-backup")
async def get_local_backup_settings():
    """Get local backup settings."""
    load_local_backup_settings()
    folder = (local_backup_settings.get("folder") or "/media/Music/Wake Up and Smell the Coffee").strip()
    folder_ok = bool(folder) and Path(folder).exists() and Path(folder).is_dir()
    file_count = 0
    if folder_ok:
        try:
            file_count = len(_list_audio_files(Path(folder)))
        except Exception:
            file_count = 0
    return {
        "enabled": bool(local_backup_settings.get("enabled")),
        "folder": folder,
        "folder_ok": folder_ok,
        "file_count": file_count,
        "extensions": local_backup_settings.get("extensions") or [],
        "volume": int(local_backup_settings.get("volume", 30)),
        "device_name": (local_backup_settings.get("device_name") or "").strip(),
        "device_ip": (local_backup_settings.get("device_ip") or "").strip(),
        "last_updated": local_backup_settings.get("last_updated"),
    }


@app.post("/api/settings/local-backup")
async def set_local_backup_settings(
    enabled: bool = Form(False),
    folder: str = Form(""),
    volume: int = Form(30),
    device_name: str = Form(""),
    device_ip: str = Form(""),
):
    """Update local backup settings."""
    folder = (folder or "").strip()
    if enabled:
        if not folder:
            raise HTTPException(status_code=400, detail="Folder is required when Local backup is enabled")
        p = Path(folder)
        if not p.exists() or not p.is_dir():
            raise HTTPException(status_code=400, detail="Folder does not exist or is not a directory")
        if not _list_audio_files(p):
            raise HTTPException(status_code=400, detail="Folder has no playable audio files")

    local_backup_settings["enabled"] = bool(enabled)
    local_backup_settings["folder"] = folder
    local_backup_settings["volume"] = max(0, min(100, int(volume)))
    local_backup_settings["device_name"] = (device_name or "").strip()
    local_backup_settings["device_ip"] = (device_ip or "").strip()
    save_local_backup_settings()
    return {"status": "success"}


# Allowed roots for folder browser (path traversal protection)
_BROWSE_ROOTS = ("/media", "/mnt", "/data", "/home", "/")


def _is_path_allowed(path: str) -> bool:
    """Ensure path is under an allowed root."""
    p = Path(path).resolve()
    s = str(p)
    if s == "/":
        return True
    return any(s == root or s.startswith(root + os.sep) for root in _BROWSE_ROOTS if root != "/")


@app.get("/api/local-backup/browse")
async def browse_local_backup_folders(path: str = ""):
    """
    List subdirectories at path for folder picker. Restricted to /media, /mnt, /data, /home.
    """
    base = (path or "").strip()
    if not base or base == "/":
        # Use first existing allowed root, or /
        for root in _BROWSE_ROOTS:
            if root == "/" or Path(root).exists():
                base = root
                break
        else:
            base = "/"
    if not base.startswith("/"):
        base = "/" + base
    p = Path(base).expanduser().resolve()
    if not _is_path_allowed(str(p)):
        raise HTTPException(status_code=400, detail="Path not allowed (use /media, /mnt, /data, /home)")
    if not p.exists():
        # Fallback to first existing root
        for root in _BROWSE_ROOTS:
            rp = Path(root)
            if rp.exists() and rp.is_dir():
                p = rp
                break
        else:
            raise HTTPException(status_code=404, detail="Path not found")
    if not p.is_dir():
        raise HTTPException(status_code=400, detail="Not a directory")
    dirs = []
    try:
        children = list(p.iterdir())
    except PermissionError:
        raise HTTPException(status_code=403, detail="Permission denied")
    for child in sorted(children, key=lambda c: c.name.lower()):
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir():
                dirs.append({"name": child.name, "path": str(child)})
        except (PermissionError, OSError):
            continue
    roots = [{"name": root if root != "/" else "Root (/)", "path": root} for root in _BROWSE_ROOTS if root == "/" or Path(root).exists()]
    return {"path": str(p), "dirs": dirs, "roots": roots}


@app.get("/api/local-backup/files")
async def local_backup_file(path: str):
    """
    Serve a file from the configured Local backup folder (for receivers).
    File must be inside configured folder (prevents path traversal).
    """
    folder = _local_backup_folder()
    if not folder:
        raise HTTPException(status_code=404, detail="Local backup is not enabled")

    requested = Path(path).expanduser().resolve()
    allowed_root = folder.resolve()
    if not str(requested).startswith(str(allowed_root) + os.sep):
        raise HTTPException(status_code=400, detail="Invalid path")
    if not requested.exists() or not requested.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if requested.suffix.lower() not in set([e.lower() for e in (local_backup_settings.get("extensions") or [])]):
        raise HTTPException(status_code=400, detail="File type not allowed")

    media_type = mimetypes.guess_type(str(requested))[0] or "application/octet-stream"
    return FileResponse(str(requested), media_type=media_type)


@app.get("/api/airplay/bridge/status")
async def get_airplay_bridge_status():
    """Get built-in AirPlay bridge status."""
    state = dict(airplay_bridge_state)
    if airplay_bridge_process and airplay_bridge_process.poll() is not None:
        state["running"] = False
    return state


@app.post("/api/airplay/bridge/stop")
async def stop_airplay_bridge():
    """Stop built-in AirPlay bridge process."""
    _stop_airplay_bridge()
    return {"status": "success", "message": "AirPlay bridge stopped"}


@app.get("/api/local-backup/test-play")
async def test_local_backup_play(
    device_name: Optional[str] = None,
    device_ip: Optional[str] = None,
    volume: Optional[int] = None,
    stop_in_minutes: int = 5,
):
    """
    TEMP test endpoint: trigger local backup fallback immediately via GET.
    Example:
      /api/local-backup/test-play?device_name=PHANTOM&stop_in_minutes=5
    """
    if stop_in_minutes < 1 or stop_in_minutes > 120:
        raise HTTPException(status_code=400, detail="stop_in_minutes must be between 1 and 120")

    selected_device = (device_name or DEFAULT_SPEAKER or "").strip()
    if not selected_device:
        raise HTTPException(status_code=400, detail="device_name is required when DEFAULT_SPEAKER is not set")

    now = datetime.now()
    stop_dt = now + timedelta(minutes=stop_in_minutes)
    test_alarm = {
        "id": f"test_local_backup_{int(time.time())}",
        "device_name": selected_device,
        "device_ip": (device_ip or "").strip(),
        "volume": int(volume if volume is not None else DEFAULT_VOLUME),
        "shuffle": True,
        "fallback": True,  # test endpoint always triggers fallback
        "stop_hour": stop_dt.hour,
        "stop_minute": stop_dt.minute,
    }

    ok = _trigger_local_backup_fallback(test_alarm, "manual_test_endpoint")
    if not ok and airplay_bridge_state.get("running"):
        ok = True
    if not ok:
        folder = _local_backup_folder()
        detail = {
            "error": "Failed to start local backup fallback",
            "device_name": selected_device,
            "device_ip": (device_ip or "").strip() or None,
            "folder": str(folder) if folder else None,
            "airplay_last_error": airplay_bridge_state.get("last_error"),
        }
        raise HTTPException(status_code=500, detail=detail)

    return {
        "status": "success",
        "message": "Local backup playback triggered",
        "device_name": selected_device,
        "stop_time": stop_dt.strftime("%H:%M"),
        "airplay_status_url": "/api/airplay/bridge/status",
        "stop_url": "/api/airplay/bridge/stop",
        "diagnostic_scan_url": f"/api/local-backup/test-scan?device_ip={(device_ip or '').strip() or 'YOUR_PHANTOM_IP'}",
        "airplay_last_error": airplay_bridge_state.get("last_error"),
    }


@app.get("/api/local-backup/discover")
async def discover_airplay_devices():
    """
    Discover AirPlay devices on the network. Returns list for backup device dropdown.
    IP is auto-detected from scan.
    """
    async def _scan():
        try:
            from pyatv import scan
            from pyatv.const import Protocol
            loop = asyncio.get_running_loop()
            atvs = await scan(loop, protocol=Protocol.RAOP, timeout=6)
            return [{"name": a.name, "address": a.address, "identifier": a.identifier} for a in atvs]
        except Exception as e:
            return {"error": str(e)}

    try:
        devices = await _scan()
        if isinstance(devices, dict) and "error" in devices:
            return {"status": "error", "error": devices["error"], "devices": []}
        return {"status": "ok", "devices": devices}
    except Exception as e:
        return {"status": "error", "error": str(e), "devices": []}


@app.get("/api/local-backup/test-scan")
async def test_local_backup_scan(device_ip: Optional[str] = None):
    """
    Diagnostic: run pyatv scan at given IP to see if AirPlay device is discoverable.
    Example: /api/local-backup/test-scan?device_ip=192.168.1.66
    """
    ip = (device_ip or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="device_ip is required")

    async def _scan():
        try:
            from pyatv import scan
            loop = asyncio.get_running_loop()
            atvs = await scan(loop, hosts=[ip], timeout=5)
            return [{"name": a.name, "address": a.address, "identifier": a.identifier} for a in atvs]
        except Exception as e:
            return {"error": str(e)}

    try:
        devices = await _scan()
        if isinstance(devices, dict) and "error" in devices:
            return {"status": "error", "device_ip": ip, "error": devices["error"]}
        return {
            "status": "ok",
            "device_ip": ip,
            "devices_found": len(devices),
            "devices": devices,
            "hint": "If no devices found: speaker on, same LAN, AirPlay enabled." if not devices else None,
        }
    except Exception as e:
        return {"status": "error", "device_ip": ip, "error": str(e)}


@app.get("/api/local-backup/test-probe")
async def test_local_backup_probe(
    device_name: Optional[str] = None,
    device_ip: Optional[str] = None,
):
    """
    TEMP probe endpoint for local fallback connectivity.
    Example:
      /api/local-backup/test-probe?device_name=PHANTOM&device_ip=192.168.1.66
    """
    selected_device = (device_name or DEFAULT_SPEAKER or "").strip()
    resolved_ip = (device_ip or "").strip() or (selected_device and _resolve_device_ip(selected_device)) or None

    folder = _local_backup_folder()
    files_count = 0
    if folder:
        try:
            files_count = len(_list_audio_files(folder))
        except Exception:
            files_count = 0

    ports_to_check = [7000, AIRPLAY_RAOP_PORT, 49152]
    port_checks: List[Dict[str, Any]] = []
    if resolved_ip:
        for p in ports_to_check:
            port_checks.append(_check_tcp_port(resolved_ip, p))

    pyatv_ok = False
    pyatv_version = None
    try:
        import pyatv
        pyatv_ok = True
        pyatv_version = getattr(pyatv, "__version__", "unknown")
    except ImportError as e:
        pyatv_version = f"unavailable: {e}"

    return {
        "status": "ok",
        "device_name": selected_device or None,
        "device_ip": resolved_ip,
        "local_backup_enabled": bool(local_backup_settings.get("enabled")),
        "folder": str(folder) if folder else None,
        "playable_files_count": files_count,
        "pyatv_ok": pyatv_ok,
        "pyatv_version": pyatv_version,
        "port_checks": port_checks,
        "airplay_bridge_state": dict(airplay_bridge_state),
        "notes": [
            "Local backup uses pyatv (RAOP) to stream to AirPlay speakers.",
            "AirPlay 2 devices may not expose all ports as plain TCP open.",
            "If all port checks are closed, speaker and Wakeify may be on different network segments.",
        ],
    }


@app.post("/set_alarm")
async def set_alarm(request: Request):
    """Set a new alarm."""
    try:
        form = await request.form()
        playlist_uri = (form.get("playlist_uri") or "").strip()
        device_name = (form.get("device_name") or "").strip()
        if not playlist_uri or not device_name:
            raise HTTPException(status_code=400, detail="Playlist and device are required")
        hour = int(form.get("hour", 7))
        minute = int(form.get("minute", 0))
        hour_period = form.get("hour_period") or "AM"
        stop_hour = form.get("stop_hour")
        stop_minute = form.get("stop_minute")
        stop_hour_period = form.get("stop_hour_period")
        dow = form.getlist("dow") or ["mon", "tue", "wed", "thu", "fri"]
        volume = int(form.get("volume", 50))
        shuffle = form.get("shuffle") in ("on", "true", "1", "yes")
        # Fallback: hidden sends "0" when unchecked; when checked, checkbox adds "1" - take last value
        fallback_vals = form.getlist("fallback")
        fallback_bool = (fallback_vals[-1] if fallback_vals else "0") in ("1", "on", "true", "yes")
        logger.info(f"set_alarm fallback_vals={fallback_vals} fallback_bool={fallback_bool}")
        
        # Convert to 24-hour format
        if hour_period == "PM" and hour != 12:
            hour += 12
        elif hour_period == "AM" and hour == 12:
            hour = 0
        
        # Parse stop times
        parsed_stop_hour = int(stop_hour) if stop_hour and str(stop_hour).strip() else None
        parsed_stop_minute = int(stop_minute) if stop_minute and str(stop_minute).strip() else None
        
        # Get playlist name from Spotify API
        playlist_name = get_playlist_name(playlist_uri)
        
        # Create alarm
        alarm = {
            "id": f"alarm_{int(time.time())}",
            "playlist_uri": playlist_uri,
            "playlist_name": playlist_name,
            "device_name": device_name,
            "hour": hour,
            "minute": minute,
            "dow": ",".join(dow),  # Store as comma-separated string
            "volume": volume,
            "shuffle": shuffle,
            "fallback": fallback_bool,
            "active": True,
            "recurring": True,
            "created_at": datetime.now().isoformat()
        }
        
        # Add stop time if provided
        if parsed_stop_hour is not None and parsed_stop_minute is not None and stop_hour_period:
            if stop_hour_period == "PM" and parsed_stop_hour != 12:
                parsed_stop_hour += 12
            elif stop_hour_period == "AM" and parsed_stop_hour == 12:
                parsed_stop_hour = 0
            
            alarm["stop_hour"] = parsed_stop_hour
            alarm["stop_minute"] = parsed_stop_minute
        
        alarms.append(alarm)
        logger.info(f"set_alarm saved alarm {alarm['id']} fallback={alarm.get('fallback')}")
        
        # Don't clear device cache - devices don't change when alarms change
        
        # Save and reschedule synchronously to ensure it completes
        # (Background thread can fail silently, causing persistence issues)
        try:
            save_data()
            schedule_alarms()
            schedule_health_check()  # Restore health check job (schedule_alarms removes all jobs)
            logger.info(f"Successfully saved and scheduled alarm {alarm['id']}")
        except Exception as e:
            logger.error(f"Error saving/scheduling alarm {alarm.get('id', 'unknown')}: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
        
        logger.info(f"Created alarm: {alarm['id']}")
        return RedirectResponse(url="/", status_code=303)
        
    except Exception as e:
        logger.error(f"Error creating alarm: {e}")
        raise HTTPException(status_code=500, detail="Failed to create alarm")

@app.delete("/delete_alarm/{alarm_id}")
async def delete_alarm(alarm_id: str):
    """Delete an alarm."""
    global alarms
    
    try:
        alarms = [alarm for alarm in alarms if alarm['id'] != alarm_id]
        
        # Don't clear device cache - devices don't change when alarms change
        
        save_data()
        
        # Reschedule all alarms without the deleted alarm
        schedule_alarms()
        schedule_health_check()  # Restore health check job (schedule_alarms removes all jobs)
        
        logger.info(f"Deleted alarm: {alarm_id}")
        return {"status": "success"}
    except Exception as e:
        logger.error(f"Error deleting alarm: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete alarm")

@app.get("/api/playback_status")
async def get_playback_status(alarm_id: Optional[str] = None):
    """Get last playback result for Play Now feedback (poll after clicking Play Now)."""
    global last_playback_result
    if not last_playback_result:
        return {"status": "none", "message": "No playback yet"}
    if alarm_id and last_playback_result.get("alarm_id") != alarm_id:
        return {"status": "pending", "message": "Waiting for playback..."}
    return {
        "status": "success" if last_playback_result.get("success") else "failed",
        "message": last_playback_result.get("message", ""),
        "error": last_playback_result.get("error"),
    }


@app.post("/play_alarm_now/{alarm_id}")
async def play_alarm_now(alarm_id: str):
    """Play an alarm immediately."""
    global last_playback_result
    last_playback_result = {}  # Reset so frontend can poll for new result
    try:
        # Find the alarm
        alarm = None
        for a in alarms:
            if a['id'] == alarm_id:
                alarm = a
                break
        
        if not alarm:
            raise HTTPException(status_code=404, detail="Alarm not found")
        
        # Run alarm in separate thread
        alarm_thread = threading.Thread(target=run_alarm, args=(alarm,))
        alarm_thread.daemon = True
        alarm_thread.start()
        
        logger.info(f"Started immediate playback for alarm {alarm_id}")
        return {"status": "success", "message": "Playback started"}
        
    except Exception as e:
        logger.error(f"Error starting playback: {e}")
        raise HTTPException(status_code=500, detail="Failed to start playback")

@app.post("/stop_current_playback")
async def stop_current_playback():
    """Stop current Spotify playback."""
    try:
        sp = get_spotify_client()
        if not sp:
            _stop_airplay_bridge()
            return {"status": "success", "message": "Stopped local fallback playback"}
        
        # Check if anything is playing
        try:
            current = _retry_spotify_api(lambda c: c.current_playback())
            if not current or not current.get('is_playing'):
                return {"status": "info", "message": "Nothing is playing"}
        except spotipy.SpotifyException as e:
            # If we can't check, just try to stop
            if e.http_status == 404 or "NO_ACTIVE_DEVICE" in str(e):
                return {"status": "info", "message": "No active device found"}
        except Exception:
            pass
        
        # Stop playback
        try:
            _retry_spotify_api(lambda c: c.pause_playback())
            _stop_airplay_bridge()
            logger.info("Stopped current playback")
            return {"status": "success", "message": "Playback stopped"}
        except spotipy.SpotifyException as e:
            # Handle Spotify API errors gracefully
            if e.http_status == 404 or "NO_ACTIVE_DEVICE" in str(e):
                return {"status": "info", "message": "No active device found"}
            elif e.http_status == 401:
                logger.error("401 Unauthorized stopping playback - token expired or invalid")
                _reset_spotify_client_on_401()
                raise HTTPException(status_code=401, detail="Spotify authentication expired. Please re-authenticate.")
            else:
                logger.error(f"Spotify API error stopping playback (HTTP {e.http_status}): {e}")
                raise HTTPException(status_code=500, detail=f"Failed to stop playback: {str(e)}")
    except EOFError as e:
        logger.error(f"EOFError stopping playback: {e}")
        _reset_spotify_client()
        raise HTTPException(status_code=401, detail="Spotify authentication required. Please re-authenticate.")
    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        logger.error(f"Unexpected error stopping playback: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to stop playback: {str(e)}")

def _auth_error_message(spotify_error: Optional[str], exception: Optional[Exception] = None) -> str:
    """Map Spotify/exception errors to user-friendly messages."""
    if spotify_error:
        msg = {
            "access_denied": "You denied access. Click Connect again and approve the app.",
            "invalid_grant": "Redirect URI mismatch or code expired. Ensure SPOTIFY_REDIRECT_URI in .env exactly matches your Spotify Dashboard (including https, host, port, path).",
            "invalid_client": "Invalid Spotify app credentials. Check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.",
            "invalid_scope": "Invalid permission scope requested.",
            "no_code": "Missing authorization code. Please try connecting again.",
            "state_mismatch": "Login session expired or invalid. Click Connect Spotify and complete login without restarting the app.",
            "auth_failed": "Authentication failed. Check container logs for details.",
        }.get(spotify_error.lower(), f"Spotify error: {spotify_error}")
        return msg
    if exception:
        err_str = str(exception).lower()
        if "redirect" in err_str or "invalid_grant" in err_str or "400" in err_str:
            return "Redirect URI mismatch. SPOTIFY_REDIRECT_URI must exactly match your Spotify Developer Dashboard (e.g. https://YOUR_IP/callback)."
        if "401" in err_str or "invalid_client" in err_str:
            return "Invalid app credentials. Check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in .env."
    return "Authentication failed. Check container logs for details."


@app.get(SPOTIFY_CONNECT_PATH)
async def connect_spotify():
    """Redirect to Spotify authorize (generates PKCE once per explicit user click)."""
    try:
        return RedirectResponse(url=start_spotify_login_redirect())
    except Exception as e:
        logger.error(f"Error starting Spotify login: {e}", exc_info=True)
        return RedirectResponse(url="/?error=auth_failed")


@app.get("/callback")
async def callback(request: Request):
    """Spotify OAuth callback."""
    code = request.query_params.get("code")
    error = request.query_params.get("error")
    
    if error:
        logger.error(f"Spotify OAuth error: {error}")
        return RedirectResponse(url=f"/?error={error}")
    
    if not code:
        logger.error("Missing authorization code in callback")
        return RedirectResponse(url="/?error=no_code")

    state = request.query_params.get("state")
    if not validate_oauth_state(state):
        logger.error("OAuth state mismatch (possible CSRF or stale login)")
        clear_oauth_pending()
        return RedirectResponse(url="/?error=state_mismatch")

    try:
        # Exchange code for token
        # Use check_cache=False to force using the new authorization code.
        # Without this, spotipy would try to validate/refresh the cached token first,
        # which fails when re-authenticating after token revocation or expiry.
        oauth = get_spotify_oauth()
        oauth.get_access_token(code, check_cache=False)

        # Verify token was saved by spotipy (it saves automatically to cache_path)
        token_info = oauth.get_cached_token()
        if not token_info:
            raise ValueError("Failed to get token after OAuth exchange")
        
        # Ensure parent directory exists (spotipy should have created it, but be safe)
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        
        # Set proper file permissions for security (rw-------)
        # Note: spotipy already saved the token to cache_path, we're just setting permissions
        if TOKEN_FILE.exists():
            try:
                os.chmod(TOKEN_FILE, 0o600)
                logger.info(f"Token saved by spotipy to {TOKEN_FILE} ({TOKEN_FILE.stat().st_size} bytes)")
            except Exception as e:
                logger.warning(f"Could not set token file permissions: {e}")
        
        reset_spotify_all()
        _reset_spotify_client()

        logger.info("Spotify authentication successful")
        return RedirectResponse(url="/?connected=true")
            
    except Exception as e:
        logger.error(f"Error in Spotify callback: {e}", exc_info=True)
        err_str = str(e).lower()
        if "redirect" in err_str or "invalid_grant" in err_str or "400" in err_str:
            return RedirectResponse(url="/?error=invalid_grant")
        if "401" in err_str or "invalid_client" in err_str:
            return RedirectResponse(url="/?error=invalid_client")
        return RedirectResponse(url="/?error=auth_failed")

if __name__ == "__main__":
    import uvicorn
    
    # SSL certificate paths
    ssl_dir = BASE_DIR / "ssl"
    # Get IP address from SPOTIFY_REDIRECT_URI
    redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", "https://localhost:443/callback")
    ip_address = redirect_uri.replace("https://", "").replace("http://", "").split("/")[0].split(":")[0]
    
    cert_file = ssl_dir / f"{ip_address}.pem"
    key_file = ssl_dir / f"{ip_address}-key.pem"
    
    # Verify SSL certificates exist
    if not cert_file.exists() or not key_file.exists():
        logger.error(f"SSL certificates not found at {cert_file} and {key_file}")
        logger.error("Wakeify requires HTTPS. Please ensure SSL certificates are generated.")
        logger.error("Certificates are auto-generated on first container start.")
        raise FileNotFoundError(f"SSL certificates required but not found. Expected: {cert_file}, {key_file}")
    
    logger.info("Starting Wakeify with HTTPS on port 443")
    # Start with HTTPS only
    uvicorn.run(
        app, 
        host="0.0.0.0", 
        port=443,
        ssl_keyfile=str(key_file),
        ssl_certfile=str(cert_file),
        log_level="info",
        access_log=False
    )
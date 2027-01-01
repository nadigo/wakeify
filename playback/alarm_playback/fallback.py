"""
Helpers for waking Spotify Connect devices and re-running Zeroconf auth flows.
"""

import logging
import subprocess
import threading
import time
from typing import List, Optional

import requests

from .spotify_service import get_api_wrapper
from .token_storage import can_sign_in_speakers
from .zeroconf_client import add_user, get_info

logger = logging.getLogger(__name__)

__all__ = ("_wake_device_via_ip", "sign_in_speaker")


def _wake_device_via_ip(device_ip: str, device_port: int, device_cpath: Optional[str], device_name: str) -> bool:
    """Attempt to wake a Spotify Connect device using lightweight network probes."""
    logger.info("Attempting IP wake-up for %s at %s:%s", device_name, device_ip, device_port or 80)

    # Step 1: call getInfo on the advertised Zeroconf endpoint
    try:
        cpath = device_cpath or "/spotifyconnect/zeroconf"
        if get_info(device_ip, device_port or 80, cpath, timeout_s=2.0):
            logger.info("Device %s responded to getInfo", device_name)
            return True
    except Exception as exc:  # pragma: no cover - diagnostic only
        logger.debug("getInfo probe failed for %s: %s", device_name, exc)

    # Step 2: send a quick mDNS browse for Spotify Connect services
    def _mdns_query() -> None:
        try:
            subprocess.run(
                ["avahi-browse", "-t", "_spotify-connect._tcp.local", "--resolve", "--terminate"],
                capture_output=True,
                text=True,
                timeout=2,
            )
        except Exception:  # pragma: no cover - best effort only
            pass

    thread = threading.Thread(target=_mdns_query, daemon=True)
    thread.start()
    thread.join(timeout=2)
    time.sleep(0.3)

    # Step 3: HTTP probe across common Spotify ports
    for port in {device_port or 80, 80, 8080, 4070, 4071, 4072}:
        try:
            response = requests.get(f"http://{device_ip}:{port}/", timeout=1.0)
            if response.status_code in (200, 204, 400, 404):
                logger.info("HTTP probe succeeded for %s on port %s", device_name, port)
                return True
        except requests.RequestException:
            continue

    # Step 4: final ICMP ping
    try:
        result = subprocess.run(
            ["ping", "-c", "2", "-W", "1", device_ip],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            logger.info("ICMP ping succeeded for %s", device_name)
            return True
    except Exception as exc:  # pragma: no cover - diagnostic only
        logger.debug("ICMP ping failed for %s: %s", device_name, exc)

    logger.debug("No wake-up probes succeeded for %s", device_name)
    return False


def sign_in_speaker(ip: str, port: int, cpath: Optional[str], device_name: str, known_names: List[str]) -> bool:
    """Sign the speaker in to Spotify if the account cannot already see it."""
    api = get_api_wrapper()
    names = {name.lower().strip() for name in [device_name, *known_names] if name}
    if any((d.name or "").lower().strip() in names for d in api.get_devices(force_refresh=True)):
        return True
    if not can_sign_in_speakers():
        logger.warning("Cannot sign %s in: reconnect Spotify to grant the streaming permission", device_name)
        return False
    return add_user(ip, port, cpath or "", "access_token", api.speaker_login_creds(), timeout_s=5.0)

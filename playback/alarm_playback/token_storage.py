"""
Shared token file storage utilities for Spotify OAuth.

Provides a process-wide lock for token file operations so spotify_client and
TokenManager (spotify_api) can safely read/write the same token.json without races.
"""

import os
import threading

BASE_DIR = os.getenv("BASE_DIR", "/data/wakeify")
TOKEN_FILE_PATH = os.path.join(BASE_DIR, "data", "token.json")

# Process-wide lock for token file read/write (prevents races between background
# refresh, health check, and playback token operations)
token_file_lock = threading.Lock()

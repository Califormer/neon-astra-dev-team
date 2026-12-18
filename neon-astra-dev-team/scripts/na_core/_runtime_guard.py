"""Check platform requirements before loading any runner dependencies."""
import os
import sqlite3
import sys


def assert_runtime_supported():
    if os.name != "posix" or sys.version_info < (3, 11) or sqlite3.sqlite_version_info < (3, 35, 0):
        raise SystemExit("Neon + Astra requires POSIX, Python >= 3.11 and SQLite >= 3.35.0")

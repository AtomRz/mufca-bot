"""
Export copies of the bot's two SQLite databases (Backup tab -> "Export databases").

    mufca    data/mufca.db    signal history, bot state, filter stats, spread history, ...
    candles  data/candles.db  the local candle archive

The live files are never handed out directly: each export is a consistent snapshot taken
with SQLite's online backup API (safe while the bot is writing) into a temp file. The mufca
snapshot has the secrets stripped first - the push-device FCM tokens (kv "devices") - so the
file can be shared for offline testing. Everything else is exported as is.
"""

import logging
import os
import sqlite3
import tempfile
from typing import Dict, Tuple

import candles
import storage

logger = logging.getLogger(__name__)

# kv rows that must never leave the box
_SECRET_KV = ("devices",)


class ExportError(Exception):
    """A problem the caller can show to the user as-is."""


def _sources() -> Dict[str, str]:
    return {"mufca": storage.DB_FILE, "candles": candles.DB_FILE}


def names() -> Tuple[str, ...]:
    return tuple(_sources())


def cleanup(path: str) -> None:
    """Removes a snapshot and any SQLite side files."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def export_snapshot(name: str) -> Tuple[str, str]:
    """Writes a snapshot of database `name` to a temp file; returns (path, download file name).
    The caller deletes the file when done. Blocking - run it in a thread."""
    src = _sources().get(name)
    if src is None:
        raise ExportError(f"Unknown database '{name}' (use one of: {', '.join(names())})")
    if not os.path.exists(src):
        raise ExportError(f"{os.path.basename(src)} does not exist yet")
    fd, tmp = tempfile.mkstemp(prefix=f"mufca-export-{name}-", suffix=".db")
    os.close(fd)
    try:
        s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
        d = sqlite3.connect(tmp)
        try:
            s.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")  # one self-contained file, no -wal/-shm beside it
            if name == "mufca":
                for key in _SECRET_KV:
                    d.execute("DELETE FROM kv WHERE name = ?", (key,))
                d.commit()
                d.execute("VACUUM")  # the removed tokens must not linger in free pages
        finally:
            d.close()
            s.close()
    except Exception as e:
        cleanup(tmp)
        logger.error(f"db export of {name} failed: {e}", exc_info=True)
        raise ExportError(f"Could not export {name}: {e}")
    return tmp, os.path.basename(src)

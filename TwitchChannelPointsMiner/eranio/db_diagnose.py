"""Explains SQLite errors on the statistics database in plain German."""

import logging
import os
import shutil
import threading
import time

try:
    import sqlite3
except ImportError:
    sqlite3 = None

logger = logging.getLogger(__name__)

REPEAT_SECONDS = 30 * 60
LOW_SPACE_BYTES = 50 * 1024 * 1024
SUFFIXES = ("", "-wal", "-shm", "-journal")
MARKERS = (
    "disk i/o error",
    "readonly database",
    "unable to open database file",
    "database or disk is full",
)

_lock = threading.Lock()
_last = {}


def reset():
    with _lock:
        _last.clear()


def _relevant(error):
    if sqlite3 is None or not isinstance(error, sqlite3.DatabaseError):
        return False
    text = str(error).lower()
    return any(marker in text for marker in MARKERS)


def _uid():
    getter = getattr(os, "getuid", None)
    return getter() if getter else None


def _diagnose(db_path, error):
    if not _relevant(error):
        return None
    path = os.path.abspath(os.fspath(db_path))
    folder = os.path.dirname(path)
    name = os.path.basename(path)
    uid = _uid()
    if not os.path.isdir(folder):
        return "folder", f"Statistik-Datenbank: Der Ordner {folder} existiert nicht."
    for suffix in SUFFIXES:
        target = path + suffix
        try:
            info = os.stat(target)
        except FileNotFoundError:
            if suffix == "":
                return "missing", f"Statistik-Datenbank: Die Datei {name} fehlt."
            continue
        except OSError:
            continue
        if uid is not None and info.st_uid != uid:
            return (
                f"owner:{suffix}",
                f"Statistik-Datenbank: {name + suffix} gehört Benutzer {info.st_uid}, "
                f"der Miner läuft als {uid} und darf nicht schreiben. Vermutlich wurde "
                "die Datenbank von außen mit anderem Benutzer geöffnet. Ein Neustart "
                "des Miners behebt das.",
            )
        if not os.access(target, os.W_OK):
            return (
                f"access:{suffix}",
                f"Statistik-Datenbank: Der Miner hat kein Schreibrecht auf {name + suffix}.",
            )
    if not os.access(folder, os.W_OK):
        return (
            "folder-access",
            f"Statistik-Datenbank: Der Miner hat kein Schreibrecht im Ordner {folder}.",
        )
    try:
        free = shutil.disk_usage(folder).free
    except OSError:
        free = None
    if free is not None and free < LOW_SPACE_BYTES:
        return (
            "space",
            f"Statistik-Datenbank: Der Datenträger ist voll, nur noch {free // (1024 * 1024)} MB frei.",
        )
    return (
        "unknown",
        f"Statistik-Datenbank: {error}. Ursache nicht erkennbar (Besitzer und Platz in Ordnung).",
    )


def explain(db_path, error):
    try:
        result = _diagnose(db_path, error)
    except Exception:
        return None
    return result[1] if result else None


def report(db_path, error, now=None):
    try:
        result = _diagnose(db_path, error)
        if result is None:
            return None
        cause, text = result
        now = time.time() if now is None else now
        key = f"db:{os.path.abspath(os.fspath(db_path))}:{cause}"
        with _lock:
            last = _last.get(key)
            if last is not None and now - last < REPEAT_SECONDS:
                return None
            _last[key] = now
        logger.warning(text)
        from TwitchChannelPointsMiner.eranio import selfcheck

        selfcheck.warn(text, now, key=key)
        return text
    except Exception:
        return None

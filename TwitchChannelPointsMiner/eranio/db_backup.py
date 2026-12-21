"""Weekly backup of the statistics database.

Sundays at night (03:00 to 04:59, Europe/Berlin or the set time zone) the database is
copied with the online backup API of sqlite3 (safe while the miner writes) to
``<folder of the database>/_backup/analytics_YYYY-MM-DD.sqlite3``.  The last four
copies are kept.  The copy runs in its own thread, never in the minute watcher; the
size is logged.  Switch ``analytics_backup`` (default on).
"""

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)

KEEP = 4
FOLDER = "_backup"
PREFIX = "analytics_"
SUFFIX = ".sqlite3"
NIGHT_HOURS = (3, 4)
SUNDAY = 6
RETRY_SECONDS = 25 * 60


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.last_day = None
        self.retry_at = 0.0


STATE = State()


def _database():
    try:
        from TwitchChannelPointsMiner.eranio import analytics_store

        return analytics_store.STATE.db
    except Exception:
        return None


def enabled():
    from TwitchChannelPointsMiner.eranio import dashboard

    return dashboard.option("analytics_backup", True)


def is_due(now):
    """``now`` is a timezone aware datetime."""

    return now.weekday() == SUNDAY and now.hour in NIGHT_HOURS


def target_path(db_path, now):
    return os.path.join(os.path.dirname(db_path), FOLDER, f"{PREFIX}{now.strftime('%Y-%m-%d')}{SUFFIX}")


def prune(folder, keep=KEEP):
    names = sorted(n for n in os.listdir(folder) if n.startswith(PREFIX) and n.endswith(SUFFIX))
    removed = names[:-keep] if keep > 0 else names
    for name in removed:
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            logger.debug("Alte Sicherung nicht gelöscht: %s", name, exc_info=True)
    return removed


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.debug("Datei nicht gelöscht: %s", path, exc_info=True)


def backup(db_path, now):
    """Copies the database; returns the path or None when it already exists."""

    target = target_path(db_path, now)
    if os.path.exists(target):
        return None
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    temporary = target + ".tmp"
    _remove(temporary)
    try:
        source = sqlite3.connect(db_path, timeout=30.0)
        try:
            copy = sqlite3.connect(temporary)
            try:
                source.backup(copy)
            finally:
                copy.close()
        finally:
            source.close()
        os.replace(temporary, target)
    except BaseException:
        # A half written copy must not stay behind.
        _remove(temporary)
        raise
    prune(folder)
    logger.info(
        "Sicherung der Statistik-Datenbank: %s (%.1f MB)", os.path.basename(target), os.path.getsize(target) / 1048576
    )
    return target


def check(now=None):
    """Called from the housekeeping loop: starts the copy in a thread when it is due."""

    from TwitchChannelPointsMiner.eranio import daily_summary

    moment = datetime.fromtimestamp(time.time() if now is None else now, daily_summary.zone())
    if not is_due(moment) or not enabled():
        return False
    db = _database()
    if db is None or STATE.last_day == moment.date():
        return False
    stamp = time.time() if now is None else now
    with STATE.lock:
        if STATE.running or stamp < STATE.retry_at:
            return False
        STATE.running = True

    def work():
        try:
            backup(db.path, moment)
            # The day counts as done only after a copy was written (or exists).
            STATE.last_day = moment.date()
        except Exception:
            # Failed: one more try later in the same night.
            STATE.retry_at = stamp + RETRY_SECONDS
            logger.warning("Die Sicherung der Statistik-Datenbank ist fehlgeschlagen", exc_info=True)
        finally:
            STATE.running = False

    threading.Thread(target=work, name="Statistik-Sicherung", daemon=True).start()
    return True

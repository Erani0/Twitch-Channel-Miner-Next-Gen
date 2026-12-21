"""The one layer all statistics readers and writers go through.

``storage`` (``ERANIO_CONFIG``, environment ``ERANIO_STORAGE``):

- ``sqlite`` (default): everything lives in ``analytics.sqlite3``; the old
  channel files are imported once, packed into ``_archiv/`` and removed.
- ``json``: as before, one file per channel (the way back).
- ``both``: written to the database and to the files, read from the database
  (for a trial period).

As long as the layer is not activated (``activate``), every function here
falls back to the old behaviour, so tests and tools that never start the miner
see the files exactly as before.
"""

import atexit
import json
import logging
import os
import threading
import time
from datetime import datetime

from TwitchChannelPointsMiner.eranio import analytics_db as adb
from TwitchChannelPointsMiner.eranio import analytics_import as aimport

logger = logging.getLogger(__name__)

MODES = ("sqlite", "json", "both")
ARCHIVE_AFTER_DAYS = 14
MAINTENANCE_FIRST_DELAY = 120
MAINTENANCE_INTERVAL = 6 * 3600
MARKER_NAME = ".version_checked.json"
MARKER_MARGIN_SECONDS = 2
DOC_BASELINE = "daily_points_baseline"


class StoreState:
    def __init__(self):
        self.stop = threading.Event()
        self.reset()

    def reset(self):
        self.stop.set()
        for thread in (getattr(self, "threads", None) or []):
            if thread is not threading.current_thread():
                thread.join(timeout=5)
        db = getattr(self, "db", None)
        if db is not None:
            try:
                db.close()
            except Exception:
                logger.debug("analytics database close failed", exc_info=True)
        self.db = None
        self.mode = "json"
        self.folder = None
        self.account = None
        self.threads = []
        self.import_complete = False
        self.stop = threading.Event()
        self.importer = None
        self.last_error = None
        self.legacy_save = None


STATE = StoreState()


# -- configuration -----------------------------------------------------------
def configured_mode():
    value = os.environ.get("ERANIO_STORAGE")
    if not value:
        try:
            from TwitchChannelPointsMiner.eranio import config_file

            value = config_file.runtime_eranio_options().get("storage")
        except Exception:
            value = None
    value = str(value or "sqlite").strip().lower()
    if value not in MODES:
        logger.warning("Unbekannter Wert für storage: %r, es gilt sqlite", value)
        return "sqlite"
    return value


def uses_db():
    return STATE.db is not None and STATE.mode in ("sqlite", "both")


def reads_db():
    return uses_db()


def writes_files():
    return STATE.mode in ("json", "both") or STATE.db is None


# -- life cycle --------------------------------------------------------------
def activate(folder, account=None, mode=None, start_threads=True):
    """Open the database (when the mode needs it) and start the import and
    the daily maintenance.  Never raises: on any problem the layer stays in
    ``json`` mode and the miner runs as before."""

    STATE.reset()
    folder = os.fspath(folder)
    STATE.folder = folder
    STATE.account = account or os.path.basename(folder.rstrip("\\/"))
    mode = mode or configured_mode()
    if mode == "json":
        STATE.mode = "json"
        logger.info("Statistik: storage = json (eine Datei je Kanal)")
        return "json"
    from TwitchChannelPointsMiner.eranio import analytics_hooks

    analytics_hooks.install()
    if not analytics_hooks.hook_ready():
        STATE.mode = "json"
        logger.error(
            "Statistik: Streamer.__save_json nicht gefunden (Basis geändert?), "
            "es gilt storage = json"
        )
        return "json"
    try:
        db = adb.AnalyticsDB(os.path.join(folder, adb.FILE_NAME)).open()
    except Exception as error:
        STATE.last_error = str(error)
        STATE.mode = "json"
        logger.error(
            "Statistik-Datenbank nicht verfügbar (%s), es gilt storage = json",
            error,
        )
        return "json"
    db.on_failure = _failover
    try:
        if adb.adopt_history_file(db, os.path.join(folder, "history.sqlite3")):
            logger.info("Statistik: vorhandene History-Datei in die gemeinsame Datei übernommen")
    except Exception:
        logger.warning("Vorhandene History-Datei nicht übernommen, sie bleibt liegen", exc_info=True)
    try:
        record_versions(db)
    except Exception:
        logger.debug("versions not stored", exc_info=True)
    STATE.db = db
    STATE.mode = mode
    STATE.import_complete = db.get_meta("import_complete") == "1"
    logger.info("Statistik: storage = %s (%s)", mode, db.path)
    if start_threads:
        _start_threads()
    return mode


def version_label():
    from TwitchChannelPointsMiner import __version__

    return __version__


def record_versions(db):
    from TwitchChannelPointsMiner import __version__

    with db.transaction() as conn:
        for key, value in (
            ("miner_version", __version__),
            ("own_schema_version", str(adb.SCHEMA_VERSION)),
        ):
            db.set_meta_in(conn, key, value)


def shutdown():
    """Write what is queued and close the database (at the end of the run)."""

    db = STATE.db
    if db is None:
        return
    STATE.stop.set()
    try:
        db.flush(timeout=15)
    except Exception:
        logger.debug("analytics flush failed", exc_info=True)


def _atexit():
    try:
        STATE.reset()
    except Exception:
        pass


atexit.register(_atexit)


def _start_threads():
    db = STATE.db
    folder = STATE.folder
    needs_import = (
        not STATE.import_complete
        or (STATE.mode == "sqlite" and aimport.has_channel_files(folder))
    )
    if STATE.mode == "both" and STATE.import_complete:
        needs_import = False
    if needs_import:
        thread = threading.Thread(
            target=_import_run, name="Analytics import", daemon=True
        )
        thread.start()
        STATE.threads.append(thread)
    else:
        STATE.import_complete = True
    thread = threading.Thread(
        target=_maintenance_loop, name="Analytics maintenance", daemon=True
    )
    thread.start()
    STATE.threads.append(thread)
    return db


def _follow_info():
    from TwitchChannelPointsMiner.eranio import follows

    return follows.known(), follows.wanted_logins()


def _import_run():
    db = STATE.db
    try:
        importer = aimport.Importer(
            db,
            STATE.folder,
            followers=_follow_info,
            stop=STATE.stop,
            pack=STATE.mode == "sqlite",
        )
        STATE.importer = importer
        result = importer.run()
        if result is not None and not STATE.stop.is_set():
            STATE.import_complete = True
    except Exception:
        logger.exception("Statistik-Import abgebrochen, wird beim nächsten Start fortgesetzt")


def _failover(items, error):
    """The database stopped accepting writes: continue with files, replay
    what was queued so nothing is lost."""

    STATE.last_error = str(error)
    logger.error(
        "Statistik-Datenbank schreibt nicht mehr (%s): weiter mit storage = json",
        error,
    )
    STATE.mode = "json"
    folder = STATE.folder
    if not folder:
        return
    for item in items:
        try:
            if item[0] == "series":
                _, login, x, y, z, extra = item
                entry = {"x": x, "y": y, **(extra or {})}
                if z:
                    entry["z"] = z
                write_file_entry(folder, login, "series", entry)
            elif item[0] == "annotation":
                write_file_entry(folder, item[1], "annotations", item[3])
            elif item[0] == "streak":
                entry = {"x": item[2], "y": item[3], **(item[4] or {})}
                write_file_entry(folder, item[1], "streak", entry)
        except Exception:
            logger.debug("replay of a queued entry failed", exc_info=True)


def write_file_entry(folder, login, key, entry):
    """The old way of one entry into ``<login>.json`` (version 1)."""

    from TwitchChannelPointsMiner.classes.Settings import ANALYTICS_FILE_MUTEX
    from TwitchChannelPointsMiner.data_migration import ANALYTICS_DATA_VERSION

    path = os.path.join(folder, f"{login}.json")
    with ANALYTICS_FILE_MUTEX:
        data = {}
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        data["version"] = ANALYTICS_DATA_VERSION
        data.setdefault(key, []).append(entry)
        temporary = path + ".temp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4)
        os.replace(temporary, path)


# -- maintenance ---------------------------------------------------------------
MAINTENANCE_IMPORT_RETRY = 60


def import_unfinished():
    """Ob der Import der alten Dateien noch läuft oder aussteht: dann wartet
    die Pflege (Archiv, Export, VACUUM), damit nichts Halbes gesichert wird."""

    db = STATE.db
    if db is None or STATE.mode not in ("sqlite", "both"):
        return False
    return db.get_meta("import_complete") != "1"


def _maintenance_loop():
    if STATE.stop.wait(MAINTENANCE_FIRST_DELAY):
        return
    while True:
        wait = MAINTENANCE_INTERVAL
        try:
            if import_unfinished():
                wait = MAINTENANCE_IMPORT_RETRY
            else:
                maintenance_once()
        except Exception:
            logger.exception("Statistik-Pflege fehlgeschlagen")
        if STATE.stop.wait(wait):
            return


def maintenance_once(now=None):
    """Archive run and export, each at most once a day."""

    db = STATE.db
    if db is None:
        return {}
    if import_unfinished():
        return {"waiting_for_import": True}
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    done = {}
    if db.get_meta("last_archive_day") != today:
        archived = archive_run(now)
        if archived is not None:
            db.set_meta("last_archive_day", today)
            done["archived"] = archived
    month = datetime.fromtimestamp(now).strftime("%Y-%m")
    if STATE.mode in ("sqlite", "both") and db.get_meta("last_maintenance_month") != month:
        result = vacuum_now(now)
        if not result["done"] and "übersprungen" in result["reason"]:
            db.set_meta("last_maintenance_month", month)  # once a month, say so, try next month
        done["maintenance"] = result["done"]
    if db.get_meta("last_export_day") != today and STATE.mode in ("sqlite", "both"):
        from TwitchChannelPointsMiner.eranio import analytics_export

        analytics_export.export_all(db, STATE.folder, STATE.account)
        db.set_meta("last_export_day", today)
        done["export"] = True
    return done


def archive_run(now=None):
    """Move streak entries of channels nobody follows into the archive
    table.  Needs a loaded follow list (never guesses).  Returns the number
    of channels moved, or None when it could not run."""

    db = STATE.db
    if db is None:
        return None
    now = time.time() if now is None else now
    if db.get_meta("follows_synced_at") is None:
        return None
    followed, configured = db.follow_state()
    from TwitchChannelPointsMiner.eranio import follows

    followed |= follows.STATE.followed
    configured |= follows.STATE.configured
    cutoff = now - ARCHIVE_AFTER_DAYS * 86400
    recent = {
        row["login"]
        for row in db.reader().execute(
            "SELECT login FROM eranio_follows WHERE unfollowed_at IS NOT NULL "
            "AND unfollowed_at > ?",
            (cutoff,),
        )
    }
    moved = 0
    for login in db.archive_candidates(cutoff * 1000, followed, configured):
        if login in recent:
            continue
        reason = (
            "unfollowed_no_points_14d"
            if db.reader()
            .execute("SELECT 1 FROM eranio_follows WHERE login = ?", (login,))
            .fetchone()
            else "streak_not_followed_14d"
        )
        if db.archive_channel(login, reason, "maintenance", now):
            moved += 1
    if moved:
        logger.info("Statistik: %d Kanäle ohne Punkte-Verlauf ins Archiv verschoben", moved)
    return moved


# -- writing -------------------------------------------------------------------
def build_entry(streamer, key, data, event_type):
    from datetime import datetime as dt

    entry = {} if data is None else dict(data)
    now = dt.now().replace(microsecond=0)
    entry.update({"x": round(dt.timestamp(now) * 1000)})
    if key == "series":
        entry.update({"y": streamer.channel_points})
        if event_type is not None:
            entry.update({"z": event_type.replace("_", " ").title()})
    return entry


def record_entry(streamer, original, key, data, event_type):
    """Replacement of ``Streamer.__save_json``."""

    mode = STATE.mode
    if STATE.db is None or mode == "json":
        return original(streamer, key, data, event_type)
    login = adb.clean_login(streamer.username)
    entry = build_entry(streamer, key, data, event_type)
    x = entry["x"]
    if key == "series":
        y = entry.get("y")
        if adb.is_number(y):
            extra = {k: v for k, v in entry.items() if k not in ("x", "y", "z")}
            STATE.db.add_series(login, x, y, entry.get("z"), extra or None)
    elif key == "streak":
        y = entry.get("y")
        if adb.is_number(y):
            extra = {k: v for k, v in entry.items() if k not in ("x", "y")}
            STATE.db.add_streak(login, x, y, extra or None)
    elif key == "annotations":
        STATE.db.add_annotation(login, x, entry)
    if mode == "both":
        return original(streamer, key, data, event_type)
    return None


# -- reading -------------------------------------------------------------------
def _file_name(login):
    return f"{login}.json"


def _pending_file(login):
    """The old file of a channel the import has not taken over yet."""

    if STATE.import_complete or not STATE.folder:
        return None
    path = os.path.join(STATE.folder, _file_name(login))
    try:
        info = os.stat(path)
    except OSError:
        return None
    known = STATE.db.import_state().get(_file_name(login)) if STATE.db else None
    if known is not None and known[0] == info.st_size:
        return None
    return path


def _read_old_file(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _merge_lists(left, right, key):
    seen = set()
    merged = []
    for entry in list(left) + list(right):
        if not isinstance(entry, dict):
            continue
        marker = key(entry)
        if marker in seen:
            continue
        seen.add(marker)
        merged.append(entry)
    return merged


def read_channel(login, start_ms=None, end_ms=None):
    """The channel in the old file layout, or None when it does not exist.
    A channel whose file is not imported yet is read from the file too."""

    login = adb.clean_login(login)
    if not reads_db():
        return None
    data = STATE.db.channel_data(login, start_ms, end_ms)
    exists = STATE.db.has_channel(login)
    pending = _pending_file(login)
    if pending is not None:
        old = _read_old_file(pending)
        if old is not None:
            exists = True
            data["series"] = _merge_lists(
                data["series"],
                old.get("series") or [],
                lambda e: (e.get("x"), e.get("y"), e.get("z")),
            )
            data["annotations"] = _merge_lists(
                data["annotations"],
                old.get("annotations") or [],
                lambda e: (e.get("x"), json.dumps(e, sort_keys=True)),
            )
            data["streak"] = _merge_lists(
                data["streak"], old.get("streak") or [], lambda e: (e.get("x"), e.get("y"))
            )
    if data is not None:
        data["series"].sort(key=lambda e: (e.get("x") or 0, e.get("y") or 0))
    return data if exists else None


def hide_days():
    try:
        from TwitchChannelPointsMiner.eranio import config_file

        value = config_file.runtime_eranio_options().get("hide_unfollowed_after_days")
        return 14 if value is None else max(0, int(value))
    except Exception:
        return 14


def hidden_former(now=None, days=None):
    """Channels not followed any more for ``days`` days and not in the
    config: only hidden from the lists, their points stay untouched."""

    if STATE.db is None:
        return set()
    days = hide_days() if days is None else days
    now = time.time() if now is None else now
    rows = STATE.db.reader().execute(
        "SELECT login FROM eranio_follows WHERE followed = 0 AND configured = 0 "
        "AND unfollowed_at IS NOT NULL AND unfollowed_at < ?",
        (now - days * 86400,),
    )
    return {row[0] for row in rows}


def import_status():
    importer = STATE.importer
    running = bool(
        STATE.db is not None
        and not STATE.import_complete
        and importer is not None
    )
    done, total = importer.progress if importer is not None else (0, 0)
    from TwitchChannelPointsMiner.eranio import analytics_schema

    return {
        "running": running,
        "done": done,
        "total": total,
        "notice": analytics_schema.notice() or STATE.last_error,
    }


def visible_rows(show_former=False, now=None):
    """Rows of the channel list: channels with points history plus the
    channels fixed in the config, in the layout of ``/streamers``.  Followed
    channels without any points history are not listed."""

    from TwitchChannelPointsMiner.eranio import follows

    summaries = STATE.db.channel_summaries()
    wanted = follows.wanted_logins()
    fixed = follows.configured_logins()
    hidden = set() if show_former else hidden_former(now)
    rows = {}
    for login, row in summaries.items():
        if login in hidden and login not in wanted:
            continue
        if row["series_count"] > 0 or login in fixed:
            rows[login] = _row(login, row)
    if not STATE.import_complete:
        for login in wanted:
            if login in rows:
                continue
            path = _pending_file(login)
            old = _read_old_file(path) if path else None
            if old is None:
                continue
            series = [e for e in (old.get("series") or []) if isinstance(e, dict)]
            series = [e for e in series if adb.is_number(e.get("x"))]
            if not series and login not in fixed:
                continue
            latest = max(series, key=lambda e: e["x"], default=None)
            streak = old.get("streak") or []
            days = (
                streak[-1].get("y")
                if streak and isinstance(streak[-1], dict)
                else None
            )
            rows[login] = {
                "name": _file_name(login),
                "points": latest.get("y", 0) if latest else 0,
                "last_activity": latest["x"] if latest else 0,
                "watch_streak_days": days,
            }
    return [rows[login] for login in sorted(rows)]


def _row(login, row):
    return {
        "name": _file_name(login),
        "points": adb.number_out(row["last_points"] or 0),
        "last_activity": adb.number_out(row["last_x"] or 0),
        "watch_streak_days": adb.number_out(row["last_streak"])
        if row["last_streak"] is not None
        else None,
    }


def has_points_history(login):
    if STATE.db is None:
        return None
    summary = STATE.db.channel_summary(login)
    return bool(summary and summary["series_count"] > 0)


def delete_channel(login, source="dashboard"):
    """The dashboard's delete: the channel moves into the archive."""

    login = adb.clean_login(login)
    path = _pending_file(login)
    if path is not None:
        stat = os.stat(path)
        with STATE.db.transaction() as conn:
            aimport.Importer._record(
                conn,
                _file_name(login),
                stat.st_size,
                stat.st_mtime,
                "skipped",
                "deleted in dashboard",
                time.time(),
            )
    return STATE.db.archive_all_of(login, "deleted_in_dashboard", source)


# -- documents -----------------------------------------------------------------
def read_doc(name, legacy_path, default=None):
    """A small whole document.  Taken from the file once when the database
    does not hold it yet."""

    if reads_db():
        value = STATE.db.get_doc(name)
        if value is not None:
            return value
        value = _read_old_file(legacy_path) if legacy_path else None
        if value is None and legacy_path and os.path.isfile(legacy_path):
            try:
                with open(legacy_path, "r", encoding="utf-8") as handle:
                    value = json.load(handle)
            except (OSError, ValueError):
                value = None
        if value is not None:
            STATE.db.set_doc(name, value)
            return value
        return default
    if not legacy_path:
        return default
    try:
        with open(legacy_path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def write_doc(name, legacy_path, value, indent=None):
    """Write a small document: database, file, or both, by the mode."""

    ok = True
    if uses_db():
        try:
            STATE.db.set_doc(name, value)
        except Exception:
            logger.warning("Dokument %s nicht in der Datenbank gespeichert", name, exc_info=True)
            ok = False
    if legacy_path and (STATE.mode in ("json", "both") or not ok or STATE.db is None):
        os.makedirs(os.path.dirname(legacy_path) or ".", exist_ok=True)
        temporary = legacy_path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=indent)
        os.replace(temporary, legacy_path)
    return ok


# -- start marker (json / both) -------------------------------------------------
def migrate_fast(folder, migrate=None, now=None):
    """The base start scan opens every file to read ``version``.  Here only
    files changed since the last successful check are looked at.  Returns the
    number of files checked."""

    from TwitchChannelPointsMiner import data_migration

    migrate = migrate or data_migration._migrate_json_file
    marker_path = os.path.join(folder, MARKER_NAME)
    since = None
    try:
        with open(marker_path, "r", encoding="utf-8") as handle:
            marker = json.load(handle)
        if marker.get("version") == data_migration.ANALYTICS_DATA_VERSION:
            since = float(marker.get("checked_at"))
    except (OSError, ValueError, TypeError):
        since = None
    # A margin for file systems whose times lag or run ahead of the clock.
    started = (time.time() if now is None else now) - MARKER_MARGIN_SECONDS
    checked = 0
    try:
        iterator = os.scandir(folder)
    except OSError:
        return 0
    from pathlib import Path

    with iterator:
        for entry in iterator:
            name = entry.name
            if (
                not name.endswith(".json")
                or name in data_migration.UNVERSIONED_ANALYTICS_FILES
                or name.startswith(".")
            ):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                if since is not None and entry.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            migrate(Path(entry.path), data_migration.ANALYTICS_DATA_VERSION)
            checked += 1
    temporary = marker_path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(
            {"version": data_migration.ANALYTICS_DATA_VERSION, "checked_at": started},
            handle,
        )
    os.replace(temporary, marker_path)
    return checked


def start_migration(path):
    """Replacement of the base start scan (``_migrate_analytics_data``)."""

    from TwitchChannelPointsMiner import data_migration

    if Path_is_symlink(path):
        raise data_migration.DataMigrationError(
            f"Refusing to migrate symlinked analytics directory {path}"
        )
    mode = activate(path)
    if mode == "sqlite":
        return 0
    return migrate_fast(path)


def Path_is_symlink(path):
    return os.path.islink(path)


# -- database care -----------------------------------------------------------------
def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def db_info():
    """File size, counts, archive, last export and care, import state.  Shown
    on the settings page only (signed in), never on the public dashboard."""

    db = STATE.db
    if db is None:
        return {"active": False, "mode": STATE.mode, "error": STATE.last_error}
    archive_folder = os.path.join(STATE.folder, aimport.ARCHIVE_DIR)
    archive_size = 0
    try:
        archive_size = sum(
            _size(os.path.join(archive_folder, name)) for name in os.listdir(archive_folder)
        )
    except OSError:
        pass
    db.flush()
    return {
        "active": True,
        "mode": STATE.mode,
        "file_bytes": _size(db.path) + _size(db.path + "-wal"),
        "channels": db.count("eranio_channels"),
        "points_entries": db.count("eranio_series"),
        "streak_entries": db.count("eranio_streak"),
        "archive_rows": db.count("eranio_archive"),
        "archive_files_bytes": archive_size,
        "last_export_day": db.get_meta("last_export_day"),
        "last_maintenance": db.get_meta("last_maintenance_at"),
        "last_maintenance_result": db.get_meta("last_maintenance_result"),
        "import_complete": db.get_meta("import_complete") == "1",
        "import": import_status(),
    }


def _integrity_ok(db):
    try:
        with db._write_lock:
            verdict = db._connection.execute("PRAGMA integrity_check").fetchone()[0]
        return verdict == "ok"
    except Exception:
        return False


def vacuum_now(now=None):
    """Checkpoint, optimize and compact the database.  Needs twice the file
    size free (a one-file export is made first); otherwise it is skipped and
    says so.  No row is changed or dropped."""

    import shutil

    from TwitchChannelPointsMiner.eranio import analytics_schema

    db = STATE.db
    now = time.time() if now is None else now
    if db is None:
        return {"done": False, "reason": "Keine Datenbank aktiv."}
    size = _size(db.path) + _size(db.path + "-wal")
    free = shutil.disk_usage(os.path.dirname(db.path)).free
    if free < 2 * size:
        message = "Pflege übersprungen: weniger als der doppelte Platz der Datei frei."
        db.set_meta("last_maintenance_at", repr(now))
        db.set_meta("last_maintenance_result", message)
        logger.warning("Statistik: %s", message)
        return {"done": False, "reason": message}
    try:
        db.flush()
        export = analytics_schema.export_database(db.path, "vor-pflege")
        for old in sorted(
            name
            for name in os.listdir(os.path.dirname(export))
            if name.startswith("vor-schema-vor-pflege-") and name != os.path.basename(export)
            and not name.endswith(".sha256")
        ):
            for suffix in ("", ".sha256"):
                try:
                    os.remove(os.path.join(os.path.dirname(export), old + suffix))
                except OSError:
                    pass
        with db._write_lock:
            connection = db._connection
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("PRAGMA optimize")
            connection.execute("VACUUM")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as error:
        message = f"Pflege fehlgeschlagen: {error}"
        db.set_meta("last_maintenance_at", repr(now))
        db.set_meta("last_maintenance_result", message)
        logger.warning("Statistik: %s", message)
        return {"done": False, "reason": message}
    if _integrity_ok(db):
        # Pflege geklappt und Datenbank geprüft: die Sicherung davor wird nicht mehr gebraucht
        for suffix in ("", ".sha256"):
            try:
                os.remove(export + suffix)
            except OSError:
                pass
    else:
        message = "Pflege fehlgeschlagen: Prüfung der Datenbank danach nicht in Ordnung, Sicherung bleibt"
        db.set_meta("last_maintenance_at", repr(now))
        db.set_meta("last_maintenance_result", message)
        logger.warning("Statistik: %s", message)
        return {"done": False, "reason": message}
    after = _size(db.path)
    message = f"ok, {size} auf {after} Byte"
    db.set_meta("last_maintenance_at", repr(now))
    db.set_meta("last_maintenance_result", message)
    db.set_meta("last_maintenance_month", datetime.fromtimestamp(now).strftime("%Y-%m"))
    logger.info("Statistik-Datenbank gepflegt: %s", message)
    return {"done": True, "reason": message, "before": size, "after": after}

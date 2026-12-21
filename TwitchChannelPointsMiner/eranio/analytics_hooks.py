"""Docking of the statistics database without touching base files.

- ``Streamer._Streamer__save_json`` (the one writer of the channel files) is
  wrapped: with the database active the entry goes there, otherwise the
  original runs.
- The start scan of the base (``_migrate_analytics_data``, which opens every
  file) is replaced while the miner is constructed.
- The History import of the analytics data (``AnalyticsBackfill``) reads the
  channels from the database once the files are gone.
"""

import logging
import os
import sys
from contextlib import contextmanager

from TwitchChannelPointsMiner.eranio import analytics_db as adb
from TwitchChannelPointsMiner.eranio import analytics_store as store

logger = logging.getLogger(__name__)

STATE = {"installed": False}


def _wrap_save_json():
    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    original = Streamer._Streamer__save_json
    if getattr(original, "_eranio_wrapped", False):
        return

    def save_json(self, key, data=None, event_type="Watch"):
        if key == "series":
            from TwitchChannelPointsMiner.eranio import health

            health.note_points()
        if store.STATE.db is None or store.STATE.mode == "json":
            return original(self, key, data, event_type)
        return store.record_entry(self, original, key, data, event_type)

    save_json._eranio_wrapped = True
    save_json._eranio_original = original
    Streamer._Streamer__save_json = save_json


def _wrap_backfill():
    from TwitchChannelPointsMiner.history.backfill import AnalyticsBackfill

    if getattr(AnalyticsBackfill._files, "_eranio_wrapped", False):
        return
    original_files = AnalyticsBackfill._files
    original_read = AnalyticsBackfill._read

    def files(self):
        listed = original_files(self)
        if not store.reads_db():
            return listed
        for login in store.STATE.db.channel_names():
            summary = store.STATE.db.channel_summary(login)
            if summary and summary["series_count"] > 0:
                listed.setdefault(login, f"{login}.json")
        return listed

    def read(self, name, files, deadline):
        if store.reads_db() and store.STATE.import_complete:
            summary = store.STATE.db.channel_summary(name)
            if summary is not None and summary["series_count"] > 0:
                data = store.STATE.db.channel_data(name)
                return {
                    "series": data["series"],
                    "annotations": data["annotations"],
                }
        return original_read(self, name, files, deadline)

    files._eranio_wrapped = True
    AnalyticsBackfill._files = files
    AnalyticsBackfill._read = read


def hook_ready():
    """The writer hook sits on the Streamer (self test of the start)."""

    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    method = getattr(Streamer, "_Streamer__save_json", None)
    return getattr(method, "_eranio_wrapped", False) is True


class HistoryOff(RuntimeError):
    """Placeholder replaced below by a subclass of the base refusal, so the
    recorder turns History off for the run instead of retrying."""


def _history_off_class():
    from TwitchChannelPointsMiner.history.store import HistorySchemaTooNewError

    class Off(HistorySchemaTooNewError):
        def __init__(self, path, version, text):
            RuntimeError.__init__(self, text)
            self.path = path
            self.version = version

    return Off


def _shared_path():
    if store.STATE.db is not None and store.STATE.mode in ("sqlite", "both"):
        return store.STATE.db.path
    return None


def quick_check(path):
    import sqlite3

    connection = sqlite3.connect(path, timeout=10.0)
    try:
        return connection.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        connection.close()


def backup_history_tables(path):
    """Replacement of the History rebuild for the shared file: the file is
    never moved.  A damaged file is left alone (the layer falls back to
    files); otherwise only the History tables are copied to a backup file
    and dropped, the ``eranio_`` tables stay as they are."""

    import sqlite3
    import time as _time

    try:
        verdict = quick_check(path)
    except Exception as error:
        verdict = str(error)
    if verdict != "ok":
        store._failover([], f"database check failed: {verdict}")
        raise RuntimeError(
            "The shared database is damaged; nothing was moved or deleted"
        )
    folder = os.path.dirname(os.path.abspath(path))
    stamp = _time.strftime("%Y%m%d-%H%M%S", _time.gmtime())
    backup = os.path.join(folder, f"tabellen-sicherung-{stamp}.sqlite3")
    counter = 1
    while os.path.exists(backup):
        backup = os.path.join(folder, f"tabellen-sicherung-{stamp}-{counter}.sqlite3")
        counter += 1
    connection = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        tables = adb.history_tables(connection)
        if not tables:
            return None
        connection.execute("ATTACH DATABASE ? AS bak", (backup,))
        for name in tables:
            connection.execute(f'CREATE TABLE bak."{name}" AS SELECT * FROM main."{name}"')
        connection.execute("DETACH DATABASE bak")
        connection.execute("BEGIN IMMEDIATE")
        try:
            for name in tables:
                connection.execute(f'DROP TABLE main."{name}"')
            try:
                connection.execute("DELETE FROM sqlite_sequence")
            except sqlite3.OperationalError:
                pass
            connection.execute("PRAGMA user_version=0")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    logger.warning(
        "History-Tabellen neu angelegt, Kopie der alten in %s; die Statistik-Tabellen blieben unberührt",
        backup,
    )
    return backup


def _wrap_history_store():
    from TwitchChannelPointsMiner.history.store import HistoryStore

    if getattr(HistoryStore.__init__, "_eranio_wrapped", False):
        return
    original_init = HistoryStore.__init__
    original_backup = HistoryStore._backup_database

    global HistoryOff
    HistoryOff = _history_off_class()
    original_schema = HistoryStore._initialize_schema
    STATE["original_schema"] = original_schema

    def initialize_schema(self):
        shared = _shared_path()
        if shared and os.path.abspath(self.path) == os.path.abspath(shared):
            from TwitchChannelPointsMiner.history.store import (
                HISTORY_SCHEMA_VERSION,
                HistorySchemaTooNewError,
            )
            from TwitchChannelPointsMiner.eranio import analytics_schema

            try:
                analytics_schema.ensure(self.path, original_schema)
            except analytics_schema.AdaptationError as error:
                text = (
                    "History ist aus: die Tabellen konnten nicht angepasst werden "
                    f"({error}). Die Statistik läuft weiter, nichts wurde verändert."
                )
                analytics_schema._set_notice(text)
                logger.error("%s", text)
                raise HistoryOff(self.path, HISTORY_SCHEMA_VERSION, text) from error
        return original_schema(self)

    def init(self, path):
        path = os.fspath(path)
        shared = _shared_path()
        if (
            shared
            and os.path.basename(path) == "history.sqlite3"
            and os.path.dirname(os.path.abspath(path))
            == os.path.dirname(os.path.abspath(shared))
        ):
            path = shared
        original_init(self, path)

    def backup(self):
        shared = _shared_path()
        if shared and os.path.abspath(self.path) == os.path.abspath(shared):
            self.check_version()
            return backup_history_tables(self.path)
        return original_backup(self)

    init._eranio_wrapped = True
    HistoryStore.__init__ = init
    HistoryStore._initialize_schema = initialize_schema
    HistoryStore._backup_database = backup


def install():
    if STATE["installed"]:
        return
    try:
        _wrap_save_json()
    except Exception:
        logger.error("Statistik: Schreib-Andockstelle nicht gefunden", exc_info=True)
    try:
        from TwitchChannelPointsMiner.eranio import health

        health.wrap_gql()
    except Exception:
        logger.debug("health hook not installed", exc_info=True)
    try:
        _wrap_history_store()
    except Exception:
        logger.debug("History file hook not installed", exc_info=True)
    try:
        _wrap_backfill()
    except Exception:
        logger.debug("History import hook not installed", exc_info=True)
    STATE["installed"] = True


@contextmanager
def migration_replaced(base_class):
    """While the base constructor runs, its start scan is the database layer."""

    from TwitchChannelPointsMiner import data_migration

    module = sys.modules[base_class.__module__]
    original = module._migrate_analytics_data

    def start(path):
        try:
            return store.start_migration(path)
        except (data_migration.DataMigrationError, OSError) as error:
            raise RuntimeError(
                f"Unable to migrate analytics data in {path}: {error}"
            ) from error

    module._migrate_analytics_data = start
    try:
        yield
    finally:
        module._migrate_analytics_data = original

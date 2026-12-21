"""SQLite storage for the channel statistics.

Replaces the per-channel JSON files (``analytics/<account>/<channel>.json``).
The database is one file, ``analytics.sqlite3``.  The tables of the History
tab live in the same file (see ``analytics_hooks``); the tables of this module
carry the prefix ``eranio_`` and are never touched by a History rebuild.

Layout:

- ``eranio_series`` / ``eranio_annotations`` / ``eranio_streak``: the three
  lists of the old channel file, one row per entry, unique per entry so an
  import or a repeated write never doubles a row.
- ``eranio_channels``: one summary row per channel (point count, newest
  balance, newest streak days), so the dashboard list never reads the entries.
- ``eranio_follows``: the channels the account follows (loaded from Twitch).
- ``eranio_archive``: rows that are no longer needed, moved here with the
  time and the reason.  Nothing is ever deleted from it.
- ``eranio_import_files``: which old JSON files were taken over.
- ``eranio_daily_report``: the daily report (one row per day and channel,
  replaces the ``logs/report_<date>_<account>.xlsx`` files, see ``daily_reports``).
- ``eranio_docs``: small whole documents (drop history, points check, daily
  baseline) that used to be separate JSON files.
- ``eranio_meta``: key/value state.

Writes of single entries go through one writer thread that bundles them (every
2 seconds or 200 entries, one transaction).  Everything else writes directly
under one lock.  Reads use one connection per thread (WAL: reads never block
the writer).
"""

import json
import logging
import os
import queue
try:
    import sqlite3
except ImportError:  # no SQLite in this Python: the layer stays in files mode
    sqlite3 = None
import threading
import time
from contextlib import contextmanager

from TwitchChannelPointsMiner.eranio import db_diagnose

logger = logging.getLogger(__name__)

FILE_NAME = "analytics.sqlite3"
SCHEMA_VERSION = 1
BUNDLE_SECONDS = 2.0
BUNDLE_ROWS = 200
WRITE_RETRIES = 2

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS eranio_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_channels (
        login TEXT PRIMARY KEY,
        series_count INTEGER NOT NULL DEFAULT 0,
        last_x INTEGER,
        last_points REAL,
        last_streak REAL,
        last_streak_x INTEGER,
        last_activity INTEGER NOT NULL DEFAULT 0,
        updated_at REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_series (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        login TEXT NOT NULL,
        x INTEGER NOT NULL,
        y REAL NOT NULL,
        z TEXT NOT NULL DEFAULT '',
        extra TEXT,
        UNIQUE (login, x, y, z)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS eranio_series_x ON eranio_series (x)
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_annotations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        login TEXT NOT NULL,
        x INTEGER NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (login, x, payload)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_streak (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        login TEXT NOT NULL,
        x INTEGER NOT NULL,
        y REAL NOT NULL,
        extra TEXT,
        UNIQUE (login, x, y)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_follows (
        login TEXT PRIMARY KEY,
        followed INTEGER NOT NULL DEFAULT 1,
        configured INTEGER NOT NULL DEFAULT 0,
        followed_at TEXT,
        first_seen REAL,
        last_confirmed REAL,
        unfollowed_at REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_archive (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        login TEXT NOT NULL,
        payload TEXT NOT NULL,
        reason TEXT NOT NULL,
        archived_at REAL NOT NULL,
        source TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS eranio_archive_login ON eranio_archive (login)",
    """
    CREATE TABLE IF NOT EXISTS eranio_import_files (
        name TEXT PRIMARY KEY,
        size INTEGER,
        mtime REAL,
        status TEXT NOT NULL,
        note TEXT,
        imported_at REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_schema_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at REAL NOT NULL,
        kind TEXT NOT NULL,
        from_version TEXT,
        to_version TEXT,
        steps TEXT,
        export_file TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_docs (
        name TEXT PRIMARY KEY,
        body TEXT NOT NULL,
        updated_at REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_notify_sent (
        schluessel TEXT PRIMARY KEY,
        art TEXT NOT NULL,
        gesendet_am REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_drops_claimed (
        kampagne_id TEXT NOT NULL,
        drop_id TEXT NOT NULL,
        name TEXT,
        spiel TEXT,
        ist_abzeichen INTEGER NOT NULL DEFAULT 0,
        zeit REAL NOT NULL,
        PRIMARY KEY (kampagne_id, drop_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS eranio_drops_claimed_zeit ON eranio_drops_claimed (zeit)
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_drops_backfilled (
        kampagne_id TEXT NOT NULL,
        drop_id TEXT NOT NULL,
        name TEXT,
        spiel TEXT,
        ist_abzeichen INTEGER NOT NULL DEFAULT 0,
        zeit REAL NOT NULL,
        zeit_genau INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (kampagne_id, drop_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_drop_campaigns (
        kampagne_id TEXT PRIMARY KEY,
        spiel TEXT,
        spiel_id TEXT,
        name TEXT,
        start REAL,
        ende REAL,
        status TEXT,
        ist_quest INTEGER NOT NULL DEFAULT 0,
        anzahl_drops INTEGER NOT NULL DEFAULT 0,
        belohnungen TEXT NOT NULL DEFAULT '[]',
        braucht_konto INTEGER,
        kanaele INTEGER NOT NULL DEFAULT 0,
        erstes_sehen REAL NOT NULL,
        letztes_sehen REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS eranio_drop_campaigns_spiel ON eranio_drop_campaigns (spiel, start)
    """,
    """
    CREATE TABLE IF NOT EXISTS eranio_daily_report (
        day TEXT NOT NULL,
        streamer TEXT NOT NULL,
        points REAL,
        points_text TEXT,
        points_gained INTEGER NOT NULL DEFAULT 0,
        watch_streak_days INTEGER NOT NULL DEFAULT 0,
        followdate TEXT,
        last_stream TEXT,
        sub INTEGER NOT NULL DEFAULT 0,
        banned INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT 'live',
        updated_at REAL,
        PRIMARY KEY (day, streamer)
    )
    """,
)

_STOP = object()


def clean_login(value):
    return str(value or "").strip().lower()


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def dump(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


class AnalyticsDB:
    def __init__(self, path):
        self.path = os.fspath(path)
        self._write_lock = threading.RLock()
        self._connection = None
        self._local = threading.local()
        self._queue = queue.Queue()
        self._thread = None
        self._closed = False
        self.on_failure = None
        self.failed = False

    # -- lifecycle ---------------------------------------------------------
    def open(self):
        if sqlite3 is None:
            raise RuntimeError("sqlite3 is not available in this Python")
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        connection = sqlite3.connect(
            self.path, timeout=10.0, check_same_thread=False, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        self._connection = connection
        with self.transaction() as conn:
            for statement in SCHEMA:
                conn.execute(statement)
            row = conn.execute(
                "SELECT value FROM eranio_meta WHERE key='schema_version'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO eranio_meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif int(row[0]) > SCHEMA_VERSION:
                raise RuntimeError(
                    f"{self.path} was written by a newer version (schema {row[0]})"
                )
        self._thread = threading.Thread(
            target=self._writer_loop, name="Analytics writer", daemon=True
        )
        self._thread.start()
        return self

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.flush(timeout=15)
        self._queue.put(_STOP)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=15)
        reader = getattr(self._local, "connection", None)
        if reader is not None:
            reader.close()
            self._local.connection = None
        with self._write_lock:
            if self._connection is not None:
                try:
                    self._connection.close()
                finally:
                    self._connection = None

    @contextmanager
    def transaction(self):
        """One write transaction; commits at the end, rolls back on error."""

        with self._write_lock:
            connection = self._connection
            if connection is None:
                raise RuntimeError("analytics database is closed")
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    def reader(self):
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(self.path, timeout=10.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=10000")
            self._local.connection = connection
        return connection

    # -- bundled single-entry writes ---------------------------------------
    def add_series(self, login, x, y, z=None, extra=None):
        self._queue.put(("series", clean_login(login), x, y, z or "", extra))

    def add_annotation(self, login, x, payload):
        self._queue.put(("annotation", clean_login(login), x, payload))

    def add_streak(self, login, x, y, extra=None):
        self._queue.put(("streak", clean_login(login), x, y, extra))

    def flush(self, timeout=10.0):
        """Wait until everything queued so far is written."""

        if self._thread is None or not self._thread.is_alive():
            return True
        event = threading.Event()
        self._queue.put(("flush", event))
        return event.wait(timeout)

    def _writer_loop(self):
        pending = []
        deadline = None
        while True:
            if pending:
                timeout = max(0.0, deadline - time.monotonic())
            else:
                timeout = 1.0
            try:
                item = self._queue.get(timeout=timeout)
            except queue.Empty:
                item = None
            stop = item is _STOP
            events = []
            if item is not None and not stop:
                if item[0] == "flush":
                    events.append(item[1])
                else:
                    pending.append(item)
                    if deadline is None:
                        deadline = time.monotonic() + BUNDLE_SECONDS
            due = pending and (
                len(pending) >= BUNDLE_ROWS or time.monotonic() >= deadline or events
            )
            if stop or due:
                pending = self._write_bundle(pending)
                deadline = None if not pending else time.monotonic() + BUNDLE_SECONDS
            for event in events:
                event.set()
            if stop:
                return

    def _write_bundle(self, items):
        """Write the bundle; returns what could not be written (kept for the
        next round).  After repeated failures the failure hook gets the rows
        and the bundle is dropped, so the writer never blocks the miner."""

        if not items:
            return []
        error = None
        for attempt in range(WRITE_RETRIES + 1):
            try:
                with self.transaction() as connection:
                    self._apply(connection, items)
                return []
            except Exception as caught:
                error = caught
                logger.warning(
                    "Statistik-Datenbank: Schreiben fehlgeschlagen (%s), Versuch %d",
                    caught,
                    attempt + 1,
                )
                db_diagnose.report(self.path, caught)
                time.sleep(0.5)
        self.failed = True
        hook = self.on_failure
        if hook is not None:
            try:
                hook(items, error)
            except Exception:
                logger.exception("Statistik-Datenbank: Rückfall fehlgeschlagen")
        return []

    def _apply(self, connection, items):
        now = time.time()
        touched = {}
        for item in items:
            kind = item[0]
            login = item[1]
            summary = touched.setdefault(login, {})
            if kind == "series":
                _, _, x, y, z, extra = item
                inserted = insert_series(connection, login, x, y, z, extra)
                if inserted:
                    summary["series"] = summary.get("series", 0) + 1
                    summary["series_x"] = max(summary.get("series_x", x), x)
            elif kind == "annotation":
                insert_annotation(connection, login, item[2], item[3])
            elif kind == "streak":
                _, _, x, y, extra = item
                if insert_streak(connection, login, x, y, extra):
                    summary["streak"] = True
        for login, summary in touched.items():
            connection.execute(
                "INSERT OR IGNORE INTO eranio_channels (login, updated_at) VALUES (?, ?)",
                (login, now),
            )
            if summary.get("series"):
                connection.execute(
                    "UPDATE eranio_channels SET series_count = series_count + ?, "
                    "updated_at = ? WHERE login = ?",
                    (summary["series"], now, login),
                )
            refresh_channel(connection, login, now)

    # -- reading -----------------------------------------------------------
    def channel_names(self):
        rows = self.reader().execute("SELECT login FROM eranio_channels ORDER BY login")
        return [row[0] for row in rows]

    def channel_summaries(self):
        """``login -> row`` of every channel with entries."""

        rows = self.reader().execute(
            "SELECT login, series_count, last_x, last_points, last_streak, "
            "last_activity FROM eranio_channels"
        )
        return {row["login"]: dict(row) for row in rows}

    def channel_summary(self, login):
        row = (
            self.reader()
            .execute(
                "SELECT login, series_count, last_x, last_points, last_streak, "
                "last_activity FROM eranio_channels WHERE login = ?",
                (clean_login(login),),
            )
            .fetchone()
        )
        return dict(row) if row is not None else None

    def has_channel(self, login):
        return (
            self.reader()
            .execute(
                "SELECT 1 FROM eranio_channels WHERE login = ?", (clean_login(login),)
            )
            .fetchone()
            is not None
        )

    def channel_data(self, login, start_ms=None, end_ms=None):
        """The channel in the old file layout.  With a window, only the
        entries inside it plus the newest series entry before it (what the
        chart pipeline needs for a window without entries); streak entries
        always come whole, as they did from the file."""

        self.flush()
        login = clean_login(login)
        conn = self.reader()
        low = -1 if start_ms is None else start_ms
        high = 1 << 62 if end_ms is None else end_ms
        series = [
            series_entry(row)
            for row in conn.execute(
                "SELECT x, y, z, extra FROM eranio_series WHERE login = ? "
                "AND x BETWEEN ? AND ? ORDER BY x, id",
                (login, low, high),
            )
        ]
        if not series and start_ms is not None:
            row = conn.execute(
                "SELECT x, y, z, extra FROM eranio_series WHERE login = ? AND x <= ? "
                "ORDER BY x DESC, y DESC LIMIT 1",
                (login, start_ms),
            ).fetchone()
            if row is not None:
                series = [series_entry(row)]
        annotations = [
            json.loads(row[0])
            for row in conn.execute(
                "SELECT payload FROM eranio_annotations WHERE login = ? "
                "AND x BETWEEN ? AND ? ORDER BY x, id",
                (login, low, high),
            )
        ]
        streak = [
            streak_entry(row)
            for row in conn.execute(
                "SELECT x, y, extra FROM eranio_streak WHERE login = ? ORDER BY x, id",
                (login,),
            )
        ]
        return {"version": 1, "series": series, "annotations": annotations, "streak": streak}

    def iter_channel_entries(self, login):
        """The whole channel for an export, in file order."""

        return self.channel_data(login)

    # -- follows -----------------------------------------------------------
    def follow_state(self):
        """``(followed logins, configured logins)`` from the table."""

        followed, configured = set(), set()
        for row in self.reader().execute(
            "SELECT login, followed, configured FROM eranio_follows"
        ):
            if row["followed"]:
                followed.add(row["login"])
            if row["configured"]:
                configured.add(row["login"])
        return followed, configured

    def replace_follows(self, logins, configured, followed_at=None, now=None):
        """Store the freshly loaded follow list.  Channels no longer on it
        stay in the table as not followed (with the time), never removed."""

        now = time.time() if now is None else now
        logins = {clean_login(login) for login in logins if clean_login(login)}
        configured = {clean_login(login) for login in configured if clean_login(login)}
        followed_at = followed_at or {}
        with self.transaction() as conn:
            conn.execute(
                "UPDATE eranio_follows SET unfollowed_at = ?, followed = 0 "
                "WHERE followed = 1 AND unfollowed_at IS NULL",
                (now,),
            )
            for login in logins:
                conn.execute(
                    "INSERT INTO eranio_follows (login, followed, followed_at, "
                    "first_seen, last_confirmed) VALUES (?, 1, ?, ?, ?) "
                    "ON CONFLICT(login) DO UPDATE SET followed = 1, "
                    "unfollowed_at = NULL, last_confirmed = excluded.last_confirmed, "
                    "followed_at = COALESCE(excluded.followed_at, followed_at)",
                    (login, followed_at.get(login), now, now),
                )
            conn.execute("UPDATE eranio_follows SET configured = 0 WHERE configured = 1")
            for login in configured:
                conn.execute(
                    "INSERT INTO eranio_follows (login, followed, configured, "
                    "first_seen, last_confirmed, unfollowed_at) "
                    "VALUES (?, 0, 1, ?, ?, ?) ON CONFLICT(login) DO UPDATE SET "
                    "configured = 1",
                    (login, now, now, now),
                )
            self.set_meta_in(conn, "follows_synced_at", repr(now))
            self.set_meta_in(conn, "follows_count", str(len(logins)))

    # -- archive -----------------------------------------------------------
    def archive_channel(self, login, reason, source="maintenance", now=None):
        """Move the streak entries and the summary row of ``login`` into the
        archive.  Channels with points history are refused (never archived)."""

        login = clean_login(login)
        now = time.time() if now is None else now
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT series_count FROM eranio_channels WHERE login = ?", (login,)
            ).fetchone()
            if row is not None and row["series_count"] > 0:
                return False
            has_series = conn.execute(
                "SELECT 1 FROM eranio_series WHERE login = ? LIMIT 1", (login,)
            ).fetchone()
            has_annotations = conn.execute(
                "SELECT 1 FROM eranio_annotations WHERE login = ? LIMIT 1", (login,)
            ).fetchone()
            if has_series or has_annotations:
                return False
            streak = [
                streak_entry(r)
                for r in conn.execute(
                    "SELECT x, y, extra FROM eranio_streak WHERE login = ? "
                    "ORDER BY x, id",
                    (login,),
                )
            ]
            conn.execute(
                "INSERT INTO eranio_archive (kind, login, payload, reason, "
                "archived_at, source) VALUES ('streak', ?, ?, ?, ?, ?)",
                (login, dump(streak), reason, now, source),
            )
            conn.execute("DELETE FROM eranio_streak WHERE login = ?", (login,))
            conn.execute("DELETE FROM eranio_channels WHERE login = ?", (login,))
        return True

    def archive_payload(self, login, kind, payload, reason, source, now=None):
        """Put already parsed entries straight into the archive."""

        now = time.time() if now is None else now
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO eranio_archive (kind, login, payload, reason, "
                "archived_at, source) VALUES (?, ?, ?, ?, ?, ?)",
                (kind, clean_login(login), dump(payload), reason, now, source),
            )

    def archive_all_of(self, login, reason, source, now=None):
        """The dashboard's delete: every entry of the channel goes to the
        archive (including points), nothing is dropped."""

        login = clean_login(login)
        now = time.time() if now is None else now
        with self.transaction() as conn:
            payload = {
                "series": [
                    series_entry(r)
                    for r in conn.execute(
                        "SELECT x, y, z, extra FROM eranio_series WHERE login = ? "
                        "ORDER BY x, id",
                        (login,),
                    )
                ],
                "annotations": [
                    json.loads(r[0])
                    for r in conn.execute(
                        "SELECT payload FROM eranio_annotations WHERE login = ? "
                        "ORDER BY x, id",
                        (login,),
                    )
                ],
                "streak": [
                    streak_entry(r)
                    for r in conn.execute(
                        "SELECT x, y, extra FROM eranio_streak WHERE login = ? "
                        "ORDER BY x, id",
                        (login,),
                    )
                ],
            }
            if not (payload["series"] or payload["annotations"] or payload["streak"]):
                found = conn.execute(
                    "SELECT 1 FROM eranio_channels WHERE login = ?", (login,)
                ).fetchone()
                if found is None:
                    return False
            conn.execute(
                "INSERT INTO eranio_archive (kind, login, payload, reason, "
                "archived_at, source) VALUES ('channel', ?, ?, ?, ?, ?)",
                (login, dump(payload), reason, now, source),
            )
            for table in ("eranio_series", "eranio_annotations", "eranio_streak"):
                conn.execute(f"DELETE FROM {table} WHERE login = ?", (login,))
            conn.execute("DELETE FROM eranio_channels WHERE login = ?", (login,))
        return True

    def archive_candidates(self, cutoff_ms, followed, configured):
        """Channels without points history that nobody follows and whose
        newest entry is older than ``cutoff_ms``."""

        keep = set(followed) | set(configured)
        rows = self.reader().execute(
            "SELECT login, last_activity FROM eranio_channels "
            "WHERE series_count = 0 AND last_activity < ?",
            (cutoff_ms,),
        )
        return [row["login"] for row in rows if row["login"] not in keep]

    def archive_counts(self):
        rows = self.reader().execute(
            "SELECT kind, COUNT(*) FROM eranio_archive GROUP BY kind"
        )
        return {row[0]: row[1] for row in rows}

    # -- import bookkeeping --------------------------------------------------
    def import_state(self):
        rows = self.reader().execute(
            "SELECT name, size, mtime, status FROM eranio_import_files"
        )
        return {row["name"]: (row["size"], row["mtime"], row["status"]) for row in rows}

    # -- docs --------------------------------------------------------------
    def get_doc(self, name):
        row = (
            self.reader()
            .execute("SELECT body FROM eranio_docs WHERE name = ?", (name,))
            .fetchone()
        )
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError:
            return None

    def set_doc(self, name, value):
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO eranio_docs (name, body, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET body = excluded.body, "
                "updated_at = excluded.updated_at",
                (name, json.dumps(value, ensure_ascii=False), time.time()),
            )

    def doc_names(self):
        return [r[0] for r in self.reader().execute("SELECT name FROM eranio_docs")]

    # -- sent push messages ----------------------------------------------------
    def notify_claim(self, key, kind, now=None):
        """True when the key was new (now remembered), False when it was sent before."""

        with self.transaction() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO eranio_notify_sent (schluessel, art, gesendet_am) "
                "VALUES (?, ?, ?)",
                (key, kind, time.time() if now is None else now),
            )
            return cursor.rowcount > 0

    def notify_release(self, key):
        """Forgets a key whose message was never delivered, so it may be sent again."""

        with self.transaction() as conn:
            return conn.execute(
                "DELETE FROM eranio_notify_sent WHERE schluessel = ?", (key,)
            ).rowcount > 0

    # -- credited drops ----------------------------------------------------
    def drop_claimed(self, campaign_id, drop_id, name, game, is_badge, when):
        """True when the drop of this campaign was new (kept for good)."""

        with self.transaction() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO eranio_drops_claimed "
                "(kampagne_id, drop_id, name, spiel, ist_abzeichen, zeit) VALUES (?, ?, ?, ?, ?, ?)",
                (str(campaign_id or ""), str(drop_id), name, game, 1 if is_badge else 0, float(when)),
            )
            return cursor.rowcount > 0

    def claimed_drop_ids(self):
        """Drop ids already kept for good, from either table."""

        reader = self.reader()
        found = set()
        for table in ("eranio_drops_claimed", "eranio_drops_backfilled"):
            found.update(row[0] for row in reader.execute(f"SELECT drop_id FROM {table}"))
        return found

    def claimed_near(self, name, when, window=86400.0):
        """True when a drop of this name was kept within ``window`` seconds of ``when``."""

        row = self.reader().execute(
            "SELECT 1 FROM eranio_drops_claimed WHERE name = ? AND zeit BETWEEN ? AND ? "
            "UNION ALL SELECT 1 FROM eranio_drops_backfilled WHERE name = ? AND zeit BETWEEN ? AND ? LIMIT 1",
            (name, when - window, when + window, name, when - window, when + window),
        ).fetchone()
        return row is not None

    def drop_backfilled(self, campaign_id, drop_id, name, game, is_badge, when, exact):
        """True when the drop was new; its time is Twitch's (``exact``) or the first sight."""

        with self.transaction() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO eranio_drops_backfilled "
                "(kampagne_id, drop_id, name, spiel, ist_abzeichen, zeit, zeit_genau) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(campaign_id or ""), str(drop_id), name, game, 1 if is_badge else 0,
                 float(when), 1 if exact else 0),
            )
            return cursor.rowcount > 0

    def campaign_seen(self, row, now):
        """Keeps one campaign for good: first sight stays, the rest is refreshed."""

        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO eranio_drop_campaigns (kampagne_id, spiel, spiel_id, name, start, ende, "
                "status, ist_quest, anzahl_drops, belohnungen, braucht_konto, kanaele, "
                "erstes_sehen, letztes_sehen) "
                "VALUES (:id, :game, :game_id, :name, :start, :end, :status, :quest, :drops, "
                ":rewards, :account, :channels, :now, :now) "
                "ON CONFLICT(kampagne_id) DO UPDATE SET "
                "spiel = COALESCE(excluded.spiel, spiel), "
                "spiel_id = COALESCE(excluded.spiel_id, spiel_id), "
                "name = COALESCE(excluded.name, name), "
                "start = COALESCE(excluded.start, start), "
                "ende = COALESCE(excluded.ende, ende), "
                "status = excluded.status, "
                "ist_quest = excluded.ist_quest, "
                "anzahl_drops = MAX(excluded.anzahl_drops, anzahl_drops), "
                "belohnungen = CASE WHEN excluded.anzahl_drops >= anzahl_drops THEN excluded.belohnungen ELSE belohnungen END, "
                "braucht_konto = COALESCE(excluded.braucht_konto, braucht_konto), "
                "kanaele = MAX(excluded.kanaele, kanaele), "
                "letztes_sehen = excluded.letztes_sehen",
                {**row, "now": float(now)},
            )

    def campaigns_of_game(self, game):
        rows = self.reader().execute(
            "SELECT * FROM eranio_drop_campaigns WHERE spiel = ? ORDER BY start", (game,)
        ).fetchall()
        return [dict(row) for row in rows]

    def campaign_games(self):
        return [
            row[0]
            for row in self.reader().execute(
                "SELECT DISTINCT spiel FROM eranio_drop_campaigns WHERE spiel IS NOT NULL ORDER BY spiel"
            )
        ]

    def drops_claimed_between(self, low, high):
        """Rows ``(name, spiel, ist_abzeichen)`` credited in ``[low, high)`` (epoch seconds)."""

        return [
            (row[0], row[1], bool(row[2]))
            for row in self.reader().execute(
                "SELECT name, spiel, ist_abzeichen FROM eranio_drops_claimed "
                "WHERE zeit >= ? AND zeit < ? ORDER BY zeit",
                (low, high),
            ).fetchall()
        ]

    def notify_prune(self, keep_seconds, now=None):
        cutoff = (time.time() if now is None else now) - keep_seconds
        with self.transaction() as conn:
            return conn.execute(
                "DELETE FROM eranio_notify_sent WHERE gesendet_am < ?", (cutoff,)
            ).rowcount

    # -- meta --------------------------------------------------------------
    def get_meta(self, key, default=None):
        row = (
            self.reader()
            .execute("SELECT value FROM eranio_meta WHERE key = ?", (key,))
            .fetchone()
        )
        return row[0] if row is not None else default

    @staticmethod
    def set_meta_in(conn, key, value):
        conn.execute(
            "INSERT INTO eranio_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def set_meta(self, key, value):
        with self.transaction() as conn:
            self.set_meta_in(conn, key, str(value))

    def count(self, table):
        return self.reader().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def history_tables(connection):
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'eranio\\_%' ESCAPE '\\' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    )
    return [row[0] for row in rows]


def adopt_history_file(database, old_path):
    """Take the tables of an existing separate History file into this
    database once (only when this file holds none yet), then rename the old
    file to ``<name>.uebernommen``.  Returns True when something was taken."""

    if not os.path.isfile(old_path):
        return False
    with database._write_lock:
        connection = database._connection
        if history_tables(connection):
            return False
        connection.execute("ATTACH DATABASE ? AS old", (old_path,))
        try:
            version = connection.execute("PRAGMA old.user_version").fetchone()[0]
            objects = connection.execute(
                "SELECT type, name, sql FROM old.sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
                "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END"
            ).fetchall()
            connection.execute("BEGIN IMMEDIATE")
            try:
                tables = []
                for kind, name, sql in objects:
                    connection.execute(sql)
                    if kind == "table":
                        tables.append(name)
                for name in tables:
                    connection.execute(f'INSERT INTO main."{name}" SELECT * FROM old."{name}"')
                if version:
                    connection.execute(f"PRAGMA main.user_version={int(version)}")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.execute("DETACH DATABASE old")
    for extension in ("", "-wal", "-shm", "-journal"):
        source = old_path + extension
        if os.path.exists(source):
            os.replace(source, old_path + ".uebernommen" + extension)
    return True


# -- row helpers (shared with the importer) ----------------------------------
def insert_series(connection, login, x, y, z="", extra=None):
    return (
        connection.execute(
            "INSERT OR IGNORE INTO eranio_series (login, x, y, z, extra) "
            "VALUES (?, ?, ?, ?, ?)",
            (login, x, y, z or "", dump(extra) if extra else None),
        ).rowcount
        > 0
    )


def insert_annotation(connection, login, x, payload):
    return (
        connection.execute(
            "INSERT OR IGNORE INTO eranio_annotations (login, x, payload) "
            "VALUES (?, ?, ?)",
            (login, x, dump(payload)),
        ).rowcount
        > 0
    )


def insert_streak(connection, login, x, y, extra=None):
    return (
        connection.execute(
            "INSERT OR IGNORE INTO eranio_streak (login, x, y, extra) "
            "VALUES (?, ?, ?, ?)",
            (login, x, y, dump(extra) if extra else None),
        ).rowcount
        > 0
    )


def number_out(value):
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def series_entry(row):
    entry = {"x": number_out(row["x"]), "y": number_out(row["y"])}
    if row["z"]:
        entry["z"] = row["z"]
    if row["extra"]:
        entry.update(json.loads(row["extra"]))
    return entry


def streak_entry(row):
    entry = {"x": number_out(row["x"]), "y": number_out(row["y"])}
    if row["extra"]:
        entry.update(json.loads(row["extra"]))
    return entry


def refresh_channel(connection, login, now=None):
    """Recompute the summary row from the entries (one index seek each)."""

    last = connection.execute(
        "SELECT x, y FROM eranio_series WHERE login = ? ORDER BY x DESC, id ASC LIMIT 1",
        (login,),
    ).fetchone()
    streak = connection.execute(
        "SELECT x, y FROM eranio_streak WHERE login = ? ORDER BY x DESC, id DESC LIMIT 1",
        (login,),
    ).fetchone()
    newest_annotation = connection.execute(
        "SELECT MAX(x) FROM eranio_annotations WHERE login = ?", (login,)
    ).fetchone()[0]
    activity = max(
        int(last["x"]) if last else 0,
        int(streak["x"]) if streak else 0,
        int(newest_annotation or 0),
    )
    connection.execute(
        "INSERT INTO eranio_channels (login, updated_at) VALUES (?, ?) "
        "ON CONFLICT(login) DO NOTHING",
        (login, now),
    )
    connection.execute(
        "UPDATE eranio_channels SET last_x = ?, last_points = ?, last_streak = ?, "
        "last_streak_x = ?, last_activity = ?, updated_at = ? WHERE login = ?",
        (
            last["x"] if last else None,
            last["y"] if last else None,
            streak["y"] if streak else None,
            streak["x"] if streak else None,
            activity,
            now,
            login,
        ),
    )


def recount_channel(connection, login):
    connection.execute(
        "UPDATE eranio_channels SET series_count = "
        "(SELECT COUNT(*) FROM eranio_series WHERE login = ?) WHERE login = ?",
        (login, login),
    )

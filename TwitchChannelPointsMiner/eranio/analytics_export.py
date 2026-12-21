"""Daily export of the database as packed JSON, and the way back to files.

- ``export_all``: ``_export/<account>_<date>.json.gz`` with every channel in
  the old file layout, the follow list, the archive table, the daily reports and the small documents.  The newest
  14 are kept.
- ``load_export``: read such a file back into a database (same state).
- ``restore_json_files``: write the old ``<channel>.json`` files from the
  database (the way back to ``storage = "json"``).
"""

import gzip
import json
import logging
import os
import re
import time
from datetime import datetime

from TwitchChannelPointsMiner.eranio import analytics_db as adb

logger = logging.getLogger(__name__)

EXPORT_DIR = "_export"
KEEP_EXPORTS = 14
FORMAT = "eranio-analytics-export"
DOC_FILES = {
    "drop_history": "drop_history_eranio.json",
    "points_check": "points_check_eranio.json",
}


def _safe(account):
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(account))


def export_path(folder, account, day=None):
    day = day or datetime.now().strftime("%Y-%m-%d")
    return os.path.join(folder, EXPORT_DIR, f"{_safe(account)}_{day}.json.gz")


def prune_exports(folder, account, keep=KEEP_EXPORTS):
    directory = os.path.join(folder, EXPORT_DIR)
    pattern = re.compile(rf"^{re.escape(_safe(account))}_\d{{4}}-\d{{2}}-\d{{2}}\.json\.gz$")
    try:
        names = sorted(name for name in os.listdir(directory) if pattern.match(name))
    except OSError:
        return 0
    removed = 0
    for name in names[: max(0, len(names) - keep)]:
        try:
            os.remove(os.path.join(directory, name))
            removed += 1
        except OSError:
            pass
    return removed


def export_all(db, folder, account, keep=KEEP_EXPORTS, day=None):
    db.flush()
    target = export_path(folder, account, day)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = target + ".part"
    channels = db.channel_names()
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as handle:
        handle.write(
            '{"format":%s,"version":1,"account":%s,"exported_at":%s,"channels":{'
            % (
                json.dumps(FORMAT),
                json.dumps(account),
                json.dumps(time.time()),
            )
        )
        for index, login in enumerate(channels):
            if index:
                handle.write(",")
            handle.write(json.dumps(login) + ":")
            json.dump(db.channel_data(login), handle, ensure_ascii=False, separators=(",", ":"))
        handle.write('},"follows":')
        rows = db.reader().execute(
            "SELECT login, followed, configured, followed_at, first_seen, "
            "last_confirmed, unfollowed_at FROM eranio_follows"
        )
        json.dump([dict(row) for row in rows], handle)
        handle.write(',"archive":[')
        archive_rows = db.reader().execute(
            "SELECT kind, login, payload, reason, archived_at, source "
            "FROM eranio_archive ORDER BY id"
        )
        for index, row in enumerate(archive_rows):
            if index:
                handle.write(",")
            json.dump(dict(row), handle, ensure_ascii=False, separators=(",", ":"))
        handle.write('],"daily_reports":')
        report_rows = db.reader().execute(
            "SELECT day, streamer, points, points_text, points_gained, watch_streak_days, "
            "followdate, last_stream, sub, banned, source, updated_at "
            "FROM eranio_daily_report ORDER BY day, streamer"
        )
        json.dump([dict(row) for row in report_rows], handle, ensure_ascii=False, separators=(",", ":"))
        handle.write(',"docs":{')
        for index, name in enumerate(db.doc_names()):
            if index:
                handle.write(",")
            handle.write(json.dumps(name) + ":")
            json.dump(db.get_doc(name), handle, ensure_ascii=False)
        handle.write("}}")
    os.replace(temporary, target)
    removed = prune_exports(folder, account, keep)
    logger.info(
        "Statistik-Sicherung: %s (%d Kanäle, %d alte entfernt)",
        target,
        len(channels),
        removed,
    )
    return target


def load_export(db, path):
    """Read an export into ``db``; returns the number of channels read."""

    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        raise ValueError("not an analytics export")
    now = time.time()
    count = 0
    with db.transaction() as conn:
        for login, data in (payload.get("channels") or {}).items():
            login = adb.clean_login(login)
            for entry in data.get("series") or []:
                extra = {k: v for k, v in entry.items() if k not in ("x", "y", "z")}
                adb.insert_series(
                    conn, login, entry["x"], entry["y"], entry.get("z") or "", extra or None
                )
            for entry in data.get("annotations") or []:
                adb.insert_annotation(conn, login, entry["x"], entry)
            for entry in data.get("streak") or []:
                extra = {k: v for k, v in entry.items() if k not in ("x", "y")}
                adb.insert_streak(conn, login, entry["x"], entry["y"], extra or None)
            conn.execute(
                "INSERT OR IGNORE INTO eranio_channels (login, updated_at) VALUES (?, ?)",
                (login, now),
            )
            adb.recount_channel(conn, login)
            adb.refresh_channel(conn, login, now)
            count += 1
        for row in payload.get("follows") or []:
            conn.execute(
                "INSERT OR REPLACE INTO eranio_follows (login, followed, configured, "
                "followed_at, first_seen, last_confirmed, unfollowed_at) "
                "VALUES (:login, :followed, :configured, :followed_at, :first_seen, "
                ":last_confirmed, :unfollowed_at)",
                row,
            )
        for row in payload.get("archive") or []:
            known = conn.execute(
                "SELECT 1 FROM eranio_archive WHERE kind = ? AND login = ? "
                "AND archived_at = ? AND reason = ?",
                (row["kind"], row["login"], row["archived_at"], row["reason"]),
            ).fetchone()
            if known is None:
                conn.execute(
                    "INSERT INTO eranio_archive (kind, login, payload, reason, "
                    "archived_at, source) VALUES (:kind, :login, :payload, "
                    ":reason, :archived_at, :source)",
                    row,
                )
        for row in payload.get("daily_reports") or []:
            conn.execute(
                "INSERT OR REPLACE INTO eranio_daily_report (day, streamer, points, "
                "points_text, points_gained, watch_streak_days, followdate, last_stream, "
                "sub, banned, source, updated_at) VALUES (:day, :streamer, :points, "
                ":points_text, :points_gained, :watch_streak_days, :followdate, "
                ":last_stream, :sub, :banned, :source, :updated_at)",
                row,
            )
        for name, body in (payload.get("docs") or {}).items():
            conn.execute(
                "INSERT OR REPLACE INTO eranio_docs (name, body, updated_at) "
                "VALUES (?, ?, ?)",
                (name, json.dumps(body, ensure_ascii=False), now),
            )
    return count


def restore_json_files(db, folder, overwrite=False):
    """Write ``<login>.json`` (and the document files) from the database.
    Existing files stay unless ``overwrite``.  Returns the number written."""

    db.flush()
    os.makedirs(folder, exist_ok=True)
    written = 0
    for login in db.channel_names():
        path = os.path.join(folder, f"{login}.json")
        if os.path.exists(path) and not overwrite:
            continue
        data = db.channel_data(login)
        data = {k: v for k, v in data.items() if k == "version" or v}
        temporary = path + ".temp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(temporary, path)
        written += 1
    for name, filename in DOC_FILES.items():
        body = db.get_doc(name)
        path = os.path.join(folder, filename)
        if body is None or (os.path.exists(path) and not overwrite):
            continue
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(body, handle, ensure_ascii=False)
        written += 1
    return written

"""Tagesberichte in der Datenbank.

Früher entstand jeden Tag eine Datei ``logs/report_<Datum>_<Konto>.xlsx``. Jetzt
steht der laufende Tag in der Tabelle ``eranio_daily_report`` (eine Zeile je
Tag und Streamer, in der gemeinsamen Statistik-Datenbank). Die Datei entsteht
nur noch auf Wunsch als Download der Einstellungsseite, mit denselben Spalten
und derselben Gestaltung wie bisher.

- ``save_rows``: schreibt die Zeilen von ``export.build_rows`` (alle 10 Minuten).
- ``import_and_pack``: übernimmt vorhandene ``report_*.xlsx`` einmalig (fortsetzbar,
  nie doppelt, kaputte Dateien bleiben liegen), packt die übernommenen in ein
  geprüftes Archiv und entfernt sie.
- ``build_workbook``: erzeugt aus der Datenbank eine Excel-Datei (ein Blatt je Tag).
"""

import io
import logging
import os
import re
import time
from datetime import date, datetime
from pathlib import Path

from TwitchChannelPointsMiner.eranio import analytics_store

logger = logging.getLogger(__name__)

TABLE = "eranio_daily_report"
SCHEMA_META = "daily_report_schema"
SCHEMA_VERSION = "1"
FILE_PATTERN = re.compile(r"^report_(\d{4}-\d{2}-\d{2})_(.+)\.xlsx$")
DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_DAYS_PER_FILE = 366
IMPORT_PREFIX = "report:"
SUFFIXES = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12, "p": 1e15}
HEADERS = {
    "streamer": "streamer",
    "name": "streamer",
    "channel": "streamer",
    "kanal": "streamer",
    "points": "points",
    "punkte": "points",
    "followdate": "followdate",
    "followed": "followdate",
    "followedat": "followdate",
    "laststream": "last_stream",
    "sub": "sub",
    "subscribed": "sub",
    "banned": "banned",
    "ban": "banned",
    "watchstreaks": "watch",
    "watchstreak": "watch",
    "streak": "watch",
    "streaks": "watch",
    "pointsgained": "gained",
    "gained": "gained",
}


def db():
    return analytics_store.STATE.db if analytics_store.uses_db() else None


def active():
    return db() is not None


# -- Umrechnung -------------------------------------------------------------
def parse_amount(value):
    """Zahl aus einer Zelle: Zahlen bleiben, ``"1.2k"`` wird 1200 (Kurzform
    von ``_millify``), alles andere ``None``."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "")
    if not text:
        return None
    match = re.fullmatch(r"([0-9]+(?:[.,][0-9]+)?)([kmbtpKMBTP]?)", text)
    if match is None:
        return None
    number = float(match.group(1).replace(",", "."))
    return round(number * SUFFIXES.get(match.group(2).lower(), 1), 4)


def parse_int(value):
    amount = parse_amount(value)
    return None if amount is None else int(round(amount))


def parse_yes_no(value):
    if isinstance(value, bool):
        return int(value)
    text = str(value or "").strip().lower()
    if text in ("yes", "ja", "true", "1", "y", "x"):
        return 1
    if text in ("no", "nein", "false", "0", "n", ""):
        return 0
    return None


def parse_date(value):
    """ISO-Datum aus einer Zelle; unlesbarer Text bleibt als Text erhalten,
    ``...`` und leer sind ``None``."""

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if text in ("", "..."):
        return None
    for pattern in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return text


def show_date(value):
    if not value:
        return "..."
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return str(value)


# -- Schreiben ---------------------------------------------------------------
def ensure_meta(database):
    with database.transaction() as conn:
        database.set_meta_in(conn, SCHEMA_META, SCHEMA_VERSION)


def save_rows(day, rows, points_values=None, now=None, database=None):
    """Der laufende Tag: eine Zeile je Streamer, wird überschrieben."""

    database = database or db()
    if database is None:
        raise RuntimeError("Datenbank nicht aktiv")
    now = time.time() if now is None else now
    points_values = points_values or {}
    prepared = []
    for row in rows:
        name = str(row.get("Streamer", "")).strip().lower()
        if not name:
            continue
        text = row.get("Points")
        value = points_values.get(row.get("Streamer"))
        if value is None:
            value = parse_amount(text)
        prepared.append(
            (
                day,
                name,
                value,
                None if text is None else str(text),
                parse_int(row.get("Points gained")) or 0,
                parse_int(row.get("Watchstreaks")) or 0,
                parse_date(row.get("Followdate")),
                parse_date(row.get("Last Stream")),
                parse_yes_no(row.get("Sub")) or 0,
                parse_yes_no(row.get("Banned")) or 0,
                "live",
                now,
            )
        )
    with database.transaction() as conn:
        conn.executemany(
            f"INSERT INTO {TABLE} (day, streamer, points, points_text, points_gained, "
            "watch_streak_days, followdate, last_stream, sub, banned, source, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(day, streamer) DO UPDATE SET points = excluded.points, "
            "points_text = excluded.points_text, points_gained = excluded.points_gained, "
            "watch_streak_days = excluded.watch_streak_days, followdate = excluded.followdate, "
            "last_stream = excluded.last_stream, sub = excluded.sub, banned = excluded.banned, "
            "source = 'live', updated_at = excluded.updated_at",
            prepared,
        )
        database.set_meta_in(conn, SCHEMA_META, SCHEMA_VERSION)
    return len(prepared)


# -- Lesen ----------------------------------------------------------------------
def list_days(database=None):
    database = database or db()
    if database is None:
        return []
    rows = database.reader().execute(
        f"SELECT day, COUNT(*) AS streamers FROM {TABLE} GROUP BY day ORDER BY day DESC"
    )
    return [{"day": row["day"], "streamers": row["streamers"]} for row in rows]


def day_rows(day, database=None):
    database = database or db()
    cursor = database.reader().execute(
        f"SELECT * FROM {TABLE} WHERE day = ? "
        "ORDER BY COALESCE(points, -1) DESC, streamer",
        (day,),
    )
    return [dict(row) for row in cursor]


def excel_row(row):
    from TwitchChannelPointsMiner.utils import _millify

    points = row.get("points_text")
    if points is None and row.get("points") is not None:
        points = _millify(row["points"])
    return [
        row["streamer"],
        points if points is not None else 0,
        show_date(row.get("followdate")),
        show_date(row.get("last_stream")),
        "yes" if row.get("sub") else "no",
        "yes" if row.get("banned") else "no",
        row.get("watch_streak_days") or 0,
        row.get("points_gained") or 0,
    ]


def days_between(first, last, database=None):
    database = database or db()
    cursor = database.reader().execute(
        f"SELECT DISTINCT day FROM {TABLE} WHERE day >= ? AND day <= ? ORDER BY day",
        (first, last),
    )
    return [row["day"] for row in cursor]


def build_workbook(days, database=None):
    """Excel-Datei als Bytes, ein Blatt je Tag (gleiche Spalten und Gestaltung
    wie die frühere Tagesdatei). ``None`` wenn es keinen der Tage gibt."""

    from openpyxl import Workbook

    from TwitchChannelPointsMiner.eranio import export

    database = database or db()
    workbook = Workbook()
    workbook.remove(workbook.active)
    for index, day in enumerate(days[:MAX_DAYS_PER_FILE], start=1):
        rows = day_rows(day, database)
        if not rows:
            continue
        sheet = workbook.create_sheet(title=day)
        sheet.append(export.COLUMNS)
        for row in rows:
            sheet.append(excel_row(row))
        export.style_sheet(sheet, table_name=f"Tag{index}")
    if not workbook.sheetnames:
        return None
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# -- Import der alten Dateien -------------------------------------------------------
def _column_map(header):
    mapping = {}
    for index, cell in enumerate(header):
        key = re.sub(r"[^a-z]", "", str(cell or "").lower())
        field = HEADERS.get(key)
        if field and field not in mapping:
            mapping[field] = index
    return mapping


def read_report(path):
    """Zeilen (Liste von dict) einer alten Tagesdatei; wirft bei kaputten Dateien."""

    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.worksheets[0]
        rows = sheet.iter_rows(values_only=True)
        header = next(rows, None)
        if header is None:
            raise ValueError("leere Datei")
        mapping = _column_map(header)
        if "streamer" not in mapping:
            raise ValueError("keine Spalte Streamer")

        def cell(row, field):
            index = mapping.get(field)
            return row[index] if index is not None and index < len(row) else None

        result = []
        for row in rows:
            name = str(cell(row, "streamer") or "").strip().lower()
            if not name:
                continue
            raw = cell(row, "points")
            amount = parse_amount(raw)
            result.append(
                {
                    "streamer": name,
                    "points": amount,
                    "points_text": raw if isinstance(raw, str) else None,
                    "points_gained": parse_int(cell(row, "gained")) or 0,
                    "watch": parse_int(cell(row, "watch")) or 0,
                    "followdate": parse_date(cell(row, "followdate")),
                    "last_stream": parse_date(cell(row, "last_stream")),
                    "sub": parse_yes_no(cell(row, "sub")) or 0,
                    "banned": parse_yes_no(cell(row, "banned")) or 0,
                }
            )
        return result
    finally:
        workbook.close()


def report_files(logs_dir, account):
    """Die Tagesdateien dieses Kontos: ``[(Name, Tag)]`` nach Datum."""

    from TwitchChannelPointsMiner.eranio.export import safe_account_name

    wanted = safe_account_name(account)
    try:
        names = os.listdir(logs_dir)
    except OSError:
        return []
    found = []
    for name in sorted(names):
        match = FILE_PATTERN.match(name)
        if match and match.group(2).lower() == wanted:
            found.append((name, match.group(1)))
    return found


def import_reports(logs_dir, account, database=None, stop=None):
    """Übernimmt die Dateien, die noch nicht übernommen sind. Gibt
    ``{"imported": n, "rows": n, "failed": [..], "done": [Namen]}`` zurück."""

    database = database or db()
    result = {"imported": 0, "rows": 0, "failed": [], "done": []}
    if database is None:
        return result
    known = {
        row["name"]: (row["size"], row["mtime"], row["status"])
        for row in database.reader().execute(
            "SELECT name, size, mtime, status FROM eranio_import_files WHERE name LIKE ?",
            (IMPORT_PREFIX + "%",),
        )
    }
    for name, day in report_files(logs_dir, account):
        if stop is not None and stop.is_set():
            break
        path = os.path.join(logs_dir, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        previous = known.get(IMPORT_PREFIX + name)
        if previous and previous[2] == "done":
            result["done"].append(name)
            continue
        if previous and previous[2] == "failed" and previous[:2] == (stat.st_size, stat.st_mtime):
            result["failed"].append(name)
            continue
        now = time.time()
        try:
            rows = read_report(path)
            with database.transaction() as conn:
                for row in rows:
                    conn.execute(
                        f"INSERT OR IGNORE INTO {TABLE} (day, streamer, points, points_text, "
                        "points_gained, watch_streak_days, followdate, last_stream, sub, banned, "
                        "source, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'xlsx', ?)",
                        (
                            day,
                            row["streamer"],
                            row["points"],
                            row["points_text"],
                            row["points_gained"],
                            row["watch"],
                            row["followdate"],
                            row["last_stream"],
                            row["sub"],
                            row["banned"],
                            now,
                        ),
                    )
                _record(conn, name, stat, "done", f"{len(rows)} Zeilen", now)
            result["imported"] += 1
            result["rows"] += len(rows)
            result["done"].append(name)
        except Exception as error:
            logger.warning("Tagesbericht %s nicht übernommen, Datei bleibt liegen: %s", name, error)
            result["failed"].append(name)
            try:
                with database.transaction() as conn:
                    _record(conn, name, stat, "failed", str(error)[:200], now)
            except Exception:
                logger.debug("failure not recorded", exc_info=True)
    return result


def _record(conn, name, stat, status, note, now):
    conn.execute(
        "INSERT INTO eranio_import_files (name, size, mtime, status, note, imported_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET size = excluded.size, "
        "mtime = excluded.mtime, status = excluded.status, note = excluded.note, "
        "imported_at = excluded.imported_at",
        (IMPORT_PREFIX + name, stat.st_size, stat.st_mtime, status, note, now),
    )


def import_and_pack(logs_dir, account, archive_dir=None, database=None, stop=None):
    """Übernehmen, übernommene Dateien packen (geprüft) und entfernen."""

    from TwitchChannelPointsMiner.eranio import cleanup

    result = import_reports(logs_dir, account, database, stop)
    done = result["done"]
    result["packed"] = None
    if result["imported"]:
        logger.info(
            "Tagesberichte: %d Dateien mit %d Zeilen in die Datenbank übernommen",
            result["imported"],
            result["rows"],
        )
    if result["failed"]:
        logger.warning(
            "Tagesberichte: %d Dateien nicht lesbar und liegen geblieben: %s",
            len(result["failed"]),
            ", ".join(result["failed"][:10]),
        )
    if not done:
        return result
    base = Path(logs_dir).resolve().parent
    names = [f"{Path(logs_dir).name}/{name}" for name in done if os.path.isfile(os.path.join(logs_dir, name))]
    if not names:
        return result
    folder = Path(archive_dir) if archive_dir else base / "analytics" / "_archiv"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = folder / f"tagesberichte-{stamp}.tar.gz"
    counter = 1
    while target.exists():
        target = folder / f"tagesberichte-{stamp}-{counter}.tar.gz"
        counter += 1
    if not cleanup.pack_and_verify(base, names, target):
        return result
    removed = 0
    for name in names:
        try:
            os.remove(base / name)
            removed += 1
        except OSError as error:
            logger.warning("Tagesbericht %s nicht entfernt (%s)", name, error)
    result["packed"] = str(target)
    logger.info(
        "Tagesberichte: %d Dateien in %s gepackt (geprüft) und entfernt",
        removed,
        target.name,
    )
    return result

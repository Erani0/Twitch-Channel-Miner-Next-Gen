"""Schema adaptation of the shared database.

The tables of the History tab come from the base code.  When the base changes
them (new table, new column, other type, higher ``user_version``) its own
answer is to move the file aside and rebuild.  Not here: at the start the
expected schema (what the base code creates in an empty file) is compared with
the shared file, and only the difference is adapted, step by step, in one
transaction, keeping all rows:

- missing table or index: created;
- missing column that SQLite can add (nullable or with a default): ``ALTER
  TABLE ... ADD COLUMN``;
- changed column (type, NOT NULL, default, primary key) or a column SQLite
  cannot add: new table, copy of the common columns, drop, rename;
- an unknown kind of change (extra columns that a copy would lose, SQL that
  cannot be read, a failing copy): nothing is changed, History alone goes off
  (``HistoryOffError``) and the notice shows in the dashboard.

Before any adaptation the whole database is saved with the SQLite backup API
into ONE file ``_export/vor-schema-<version>-<time>.sqlite3`` (checked with
``integrity_check``, SHA-256 beside it).  ``restore_database`` puts exactly that
file back.  The ``eranio_`` tables are never part of the adaptation.
"""

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time

from TwitchChannelPointsMiner.eranio import analytics_db as adb

logger = logging.getLogger(__name__)

EXPORT_DIR = "_export"
NOTICE = {"text": None}
_EXPECTED = {}


class AdaptationError(RuntimeError):
    pass


def notice():
    return NOTICE["text"]


def _set_notice(text):
    NOTICE["text"] = text


def read_schema(connection):
    """``(tables, indexes)``: table -> {"sql", "columns"}, index -> (table, sql)."""

    tables, indexes = {}, {}
    for kind, name, table, sql in connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name NOT LIKE 'eranio\\_%' ESCAPE '\\'"
    ).fetchall():
        if kind == "table":
            columns = {}
            for cid, cname, ctype, notnull, default, pk in connection.execute(
                f'PRAGMA table_info("{name}")'
            ):
                columns[cname] = {
                    "cid": cid,
                    "type": (ctype or "").upper(),
                    "notnull": int(notnull),
                    "default": default,
                    "pk": int(pk),
                }
            tables[name] = {"sql": sql, "columns": columns}
        elif kind == "index" and sql:
            indexes[name] = (table, sql)
    return tables, indexes


def expected_schema(build):
    """What the base code creates in an empty file.  ``build(store)`` runs the
    base's own schema creation."""

    if "value" in _EXPECTED:
        return _EXPECTED["value"]
    from TwitchChannelPointsMiner.history.store import HistoryStore

    folder = tempfile.mkdtemp(prefix="expected-schema-")
    try:
        store = HistoryStore(os.path.join(folder, "expected.sqlite3"))
        build(store)
        connection = sqlite3.connect(store.path)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables, indexes = read_schema(connection)
        finally:
            connection.close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    _EXPECTED["value"] = (version, tables, indexes)
    return _EXPECTED["value"]


def _column_sql(name, column):
    parts = [f'"{name}"', column["type"]] if column["type"] else [f'"{name}"']
    if column["notnull"]:
        parts.append("NOT NULL")
    if column["default"] is not None:
        parts.append(f"DEFAULT {column['default']}")
    return " ".join(parts)


def _addable(column):
    return column["pk"] == 0 and (column["notnull"] == 0 or column["default"] is not None)


def _same(left, right):
    return all(left[key] == right[key] for key in ("type", "notnull", "default", "pk"))


def plan(expected_tables, expected_indexes, actual_tables, actual_indexes):
    """The steps (``(kind, table, detail)``) that make the actual schema
    match.  Raises ``AdaptationError`` for a change it cannot do safely."""

    steps = []
    for name, table in expected_tables.items():
        actual = actual_tables.get(name)
        if actual is None:
            steps.append(("create_table", name, table["sql"]))
            continue
        wanted = table["columns"]
        have = actual["columns"]
        missing = [c for c in wanted if c not in have]
        extra = [c for c in have if c not in wanted]
        changed = [c for c in wanted if c in have and not _same(wanted[c], have[c])]
        if not missing and not changed:
            continue
        if not changed and all(_addable(wanted[c]) for c in missing):
            for column in missing:
                steps.append(("add_column", name, _column_sql(column, wanted[column])))
            continue
        if extra:
            raise AdaptationError(
                f"table {name}: columns {extra} would be lost by a copy"
            )
        steps.append(("rebuild", name, table["sql"]))
    for name, (table, sql) in expected_indexes.items():
        if name not in actual_indexes and table in expected_tables:
            steps.append(("create_index", name, sql))
    return steps


def _rename_sql(sql, name, new_name):
    pattern = re.compile(
        rf'^(\s*CREATE\s+TABLE\s+)(["`\[]?){re.escape(name)}(["`\]]?)', re.IGNORECASE
    )
    renamed, count = pattern.subn(rf'\1"{new_name}"', sql, count=1)
    if count != 1:
        raise AdaptationError(f"table {name}: its SQL cannot be read")
    return renamed


def apply(connection, steps, expected_indexes, actual_tables):
    for kind, name, detail in steps:
        if kind == "create_table":
            connection.execute(detail)
        elif kind == "add_column":
            connection.execute(f'ALTER TABLE "{name}" ADD COLUMN {detail}')
        elif kind == "rebuild":
            temporary = f"{name}__new"
            connection.execute(_rename_sql(detail, name, temporary))
            common = [
                c
                for c in actual_tables[name]["columns"]
                if c in {
                    row[1] for row in connection.execute(f'PRAGMA table_info("{temporary}")')
                }
            ]
            columns = ", ".join(f'"{c}"' for c in common)
            connection.execute(
                f'INSERT INTO "{temporary}" ({columns}) SELECT {columns} FROM "{name}"'
            )
            connection.execute(f'DROP TABLE "{name}"')
            connection.execute(f'ALTER TABLE "{temporary}" RENAME TO "{name}"')
            for index, (table, sql) in expected_indexes.items():
                if table == name:
                    connection.execute(f'DROP INDEX IF EXISTS "{index}"')
                    connection.execute(sql)
        elif kind == "create_index":
            connection.execute(f'DROP INDEX IF EXISTS "{name}"')
            connection.execute(detail)


# -- the one-file export before an adaptation ---------------------------------------
def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_database(path, tag):
    """The whole database in one file (SQLite backup API), checked."""

    folder = os.path.join(os.path.dirname(os.path.abspath(path)), EXPORT_DIR)
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = os.path.join(folder, f"vor-schema-{tag}-{stamp}.sqlite3")
    counter = 1
    while os.path.exists(target):
        target = os.path.join(folder, f"vor-schema-{tag}-{stamp}-{counter}.sqlite3")
        counter += 1
    source = sqlite3.connect(path, timeout=30.0)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
        copy.commit()
        verdict = copy.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        copy.close()
        source.close()
    if verdict != "ok":
        os.remove(target)
        raise AdaptationError(f"export failed its check: {verdict}")
    checksum = sha256_of(target)
    with open(target + ".sha256", "w", encoding="utf-8") as handle:
        handle.write(f"{checksum}  {os.path.basename(target)}\n")
    logger.info("Datenbank vor der Schema-Anpassung gesichert: %s", target)
    return target


def restore_database(path, export):
    """Put an export back as the database.  The current file is renamed
    (``.vor-wiederherstellung-<time>``), never deleted.  The miner must be
    stopped."""

    sidecar = export + ".sha256"
    if os.path.exists(sidecar):
        with open(sidecar, "r", encoding="utf-8") as handle:
            wanted = handle.read().split()[0]
        if sha256_of(export) != wanted:
            raise AdaptationError("the export does not match its checksum")
    check = sqlite3.connect(export)
    try:
        verdict = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if verdict != "ok":
        raise AdaptationError(f"the export is damaged: {verdict}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for extension in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(path + extension):
            os.replace(path + extension, f"{path}.vor-wiederherstellung-{stamp}{extension}")
    shutil.copyfile(export, path)
    return path


def _meta(path, key):
    connection = sqlite3.connect(path, timeout=30.0)
    try:
        row = connection.execute(
            "SELECT value FROM eranio_meta WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _record(path, stored, version, steps, export_file):
    """Remember what was adapted and when (history of adaptations) and the
    schema version the History tables are at now."""

    connection = sqlite3.connect(path, timeout=30.0)
    try:
        now = time.time()
        if steps is not None:
            connection.execute(
                "INSERT INTO eranio_schema_log (at, kind, from_version, to_version, "
                "steps, export_file) VALUES (?, 'history', ?, ?, ?, ?)",
                (
                    now,
                    str(stored),
                    str(version),
                    "; ".join(f"{k} {n}" for k, n, _ in steps) or "version only",
                    os.path.basename(export_file) if export_file else None,
                ),
            )
        for key, value in (
            ("history_schema_version", str(version)),
            ("history_schema_checked_at", repr(now)),
        ):
            connection.execute(
                "INSERT INTO eranio_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        connection.commit()
    except sqlite3.Error:
        logger.debug("schema log not written", exc_info=True)
    finally:
        connection.close()


def ensure(path, build):
    """Adapt the History tables of the shared file.  Returns the steps done
    (a list, empty when nothing differed).  Raises ``AdaptationError`` when
    History has to stay off; nothing is changed then."""

    connection = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    try:
        stored = connection.execute("PRAGMA user_version").fetchone()[0]
        actual_tables, actual_indexes = read_schema(connection)
        if not actual_tables:
            return []  # empty: the base creates its schema
        version, expected_tables, expected_indexes = expected_schema(build)
        if stored > version:
            return []  # a newer build wrote it: the base refuses, as always
        if stored == 4 and version == 5:
            return []  # the base upgrades 4 to 5 in place
        if stored == version and _meta(path, "history_schema_version") == str(version):
            return []  # already at the expected version: never the same twice
        steps = plan(expected_tables, expected_indexes, actual_tables, actual_indexes)
        if not steps and stored == version:
            _record(path, stored, version, None, None)
            return []
    finally:
        connection.close()
    export_file = export_database(path, f"v{stored}-nach-v{version}")
    connection = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("BEGIN IMMEDIATE")
        try:
            apply(connection, steps, expected_indexes, actual_tables)
            connection.execute(f"PRAGMA user_version={int(version)}")
            connection.execute("COMMIT")
        except BaseException as error:
            connection.execute("ROLLBACK")
            raise AdaptationError(f"adaptation failed and was rolled back: {error}") from error
    finally:
        connection.close()
    _record(path, stored, version, steps, export_file)
    logger.warning(
        "History-Tabellen angepasst (%d Schritte, Daten erhalten): %s",
        len(steps),
        ", ".join(f"{k} {n}" for k, n, _ in steps) or "nur Version",
    )
    return steps

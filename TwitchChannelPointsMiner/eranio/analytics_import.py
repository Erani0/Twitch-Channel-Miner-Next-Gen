"""One-time import of the old per-channel JSON files into the database.

Rules:

- Every format is read: files without ``version`` (v2 to 2.6.4, "version 0"),
  version 1, with or without ``streak``.  ``<name>.json.v0.bak`` is read only
  when no newer ``<name>.json`` exists.
- Resumable and never twice: ``eranio_import_files`` remembers each file
  (size, mtime, result); the rows are unique, so a repeated file adds nothing.
  An interrupt costs at most the batch in progress.
- Broken or unknown files are logged and skipped (and stay where they are).
- Files that only hold streak entries of channels nobody follows go straight
  into the archive table.
- Only one import runs at a time (lock file).  The miner runs normally during
  the import; reads fall back to the file for a channel that is not imported
  yet (see ``analytics_store``).
- After a complete import the old files are packed into
  ``_archiv/<date>.tar.gz``, the archive is read back and compared with what
  was packed, and only then the single files are removed.  The archive stays.
"""

import hashlib
import json
import logging
import os
import socket
import tarfile
import threading
import time
from datetime import datetime

from TwitchChannelPointsMiner.eranio import analytics_db as adb

logger = logging.getLogger(__name__)

# Files in the folder that are not channel files.  Files of the miner and of
# the History import stay where they are.
KEEP_FILES = {"drops_by_category.json", "now_watching.json", "dashboard_prefs.json"}
# Whole documents that live in the database now.
DOC_FILES = {
    "drop_history_eranio.json": "drop_history",
    "points_check_eranio.json": "points_check",
}
BAK_SUFFIX = ".json.v0.bak"
LOCK_NAME = "analytics.import.lock"
LOCK_STALE_SECONDS = 600
ARCHIVE_DIR = "_archiv"
BATCH_FILES = 300
BATCH_ROWS = 20000
PROGRESS_EVERY = 1000
FOLLOW_WAIT_SECONDS = 300


class ImportStats(dict):
    def __init__(self):
        super().__init__(
            files=0,
            ok=0,
            skipped=0,
            errors=0,
            series=0,
            annotations=0,
            streak=0,
            archived=0,
            invalid_entries=0,
        )


def login_of(name):
    if name.endswith(BAK_SUFFIX):
        return name[: -len(BAK_SUFFIX)].lower()
    return name[: -len(".json")].lower()


def is_channel_file(name):
    if name in KEEP_FILES or name in DOC_FILES:
        return False
    if name.startswith("."):
        return False
    return name.endswith(".json") or name.endswith(BAK_SUFFIX)


def list_candidates(folder):
    """``name -> (size, mtime)`` of every old file, one pass, no file opened."""

    found = {}
    docs = {}
    try:
        iterator = os.scandir(folder)
    except OSError:
        return found, docs
    with iterator:
        for entry in iterator:
            name = entry.name
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if name in DOC_FILES:
                    info = entry.stat()
                    docs[name] = (info.st_size, info.st_mtime)
                    continue
                if not is_channel_file(name):
                    continue
                info = entry.stat()
            except OSError:
                continue
            found[name] = (info.st_size, info.st_mtime)
    return found, docs


def has_channel_files(folder):
    """Cheap check (stops at the first hit) whether old files are present."""

    try:
        with os.scandir(folder) as iterator:
            for entry in iterator:
                if is_channel_file(entry.name) or entry.name in DOC_FILES:
                    return True
    except OSError:
        pass
    return False


def parse_payload(data):
    """``(series, annotations, streak, invalid)`` from a decoded file.  Raises
    ``ValueError`` when it is not a channel object."""

    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    invalid = 0
    series, annotations, streak = [], [], []
    raw = data.get("series")
    for entry in raw if isinstance(raw, list) else []:
        if (
            isinstance(entry, dict)
            and adb.is_number(entry.get("x"))
            and adb.is_number(entry.get("y"))
        ):
            z = entry.get("z")
            extra = {k: v for k, v in entry.items() if k not in ("x", "y", "z")}
            series.append(
                (entry["x"], entry["y"], "" if z is None else str(z), extra or None)
            )
        else:
            invalid += 1
    raw = data.get("annotations")
    for entry in raw if isinstance(raw, list) else []:
        if isinstance(entry, dict) and adb.is_number(entry.get("x")):
            annotations.append((entry["x"], entry))
        else:
            invalid += 1
    raw = data.get("streak")
    for entry in raw if isinstance(raw, list) else []:
        if (
            isinstance(entry, dict)
            and adb.is_number(entry.get("x"))
            and adb.is_number(entry.get("y"))
        ):
            extra = {k: v for k, v in entry.items() if k not in ("x", "y")}
            streak.append((entry["x"], entry["y"], extra or None))
        else:
            invalid += 1
    return series, annotations, streak, invalid


class HashingReader:
    def __init__(self, handle):
        self.handle = handle
        self.digest = hashlib.sha256()

    def read(self, size=-1):
        chunk = self.handle.read(size)
        self.digest.update(chunk)
        return chunk


def process_alive(pid):
    """Ob ein Prozess mit dieser Nummer läuft (Windows und Linux)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # Zugriff verweigert = läuft
        code = ctypes.c_ulong()
        ok = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class FileLock:
    def __init__(self, path):
        self.path = path
        self.held = False

    def _owner(self):
        """``(pid, hostname)`` aus der Sperrdatei, sonst ``(None, None)``."""
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                parts = handle.read().split()
            return int(parts[0]), (parts[2] if len(parts) > 2 else None)
        except (OSError, ValueError, IndexError):
            return None, None

    def _stale(self):
        try:
            age = time.time() - os.path.getmtime(self.path)
        except OSError:
            return False
        pid, host = self._owner()
        if pid is not None and host in (None, socket.gethostname()):
            if pid == os.getpid():
                return False
            if not process_alive(pid):
                return True
        return age > LOCK_STALE_SECONDS

    def acquire(self):
        try:
            if self._stale():
                os.remove(self.path)
        except OSError:
            pass
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return False
        with os.fdopen(descriptor, "w") as handle:
            handle.write(f"{os.getpid()} {time.time()} {socket.gethostname()}")
        self.held = True
        return True

    def touch(self):
        try:
            os.utime(self.path, None)
        except OSError:
            pass

    def release(self):
        if self.held:
            self.held = False
            try:
                os.remove(self.path)
            except OSError:
                pass


class Importer:
    def __init__(self, db, folder, followers=None, stop=None, pack=True):
        """``followers()`` returns ``(known, logins)``: whether the follow list
        is loaded and the followed or configured channels."""

        self.db = db
        self.folder = os.fspath(folder)
        self.followers = followers or (lambda: (False, set()))
        self.stop = stop or threading.Event()
        self.pack = pack
        self.stats = ImportStats()
        self.lock = FileLock(os.path.join(self.folder, LOCK_NAME))
        self.progress = (0, 0)
        self._wait_for_follows = True

    # -- plan --------------------------------------------------------------
    def pending(self):
        found, docs = list_candidates(self.folder)
        state = self.db.import_state()
        todo = []
        for name, (size, mtime) in found.items():
            known = state.get(name)
            if known is None or known[0] != size or abs((known[1] or 0) - mtime) > 1e-6:
                todo.append((name, size, mtime))
        for name, (size, mtime) in docs.items():
            known = state.get(name)
            if known is None or known[0] != size:
                todo.append((name, size, mtime))
        todo.sort(key=lambda item: -item[1])
        return todo, found, docs

    # -- run ---------------------------------------------------------------
    def run(self):
        if not self.lock.acquire():
            logger.info("Statistik-Import: läuft bereits (Sperrdatei vorhanden)")
            return None
        try:
            todo, found, docs = self.pending()
            total = len(todo)
            self.progress = (0, total)
            if total:
                logger.info(
                    "Statistik-Import: %d Dateien werden in die Datenbank übernommen",
                    total,
                )
            if total and self._wait_for_follows:
                self._await_follows()
            batch, rows = [], 0
            done = 0
            started = time.monotonic()
            last_logged, last_log_time = 0, time.monotonic()
            for name, size, mtime in todo:
                if self.stop.is_set():
                    logger.info("Statistik-Import: angehalten, wird später fortgesetzt")
                    return self.stats
                batch.append((name, size, mtime))
                rows += size // 40 + 1
                if len(batch) >= BATCH_FILES or rows >= BATCH_ROWS:
                    done += self._flush(batch)
                    batch, rows = [], 0
                    self.lock.touch()
                    self.progress = (done, total)
                    now = time.monotonic()
                    if done - last_logged >= PROGRESS_EVERY or now - last_log_time >= 30:
                        last_logged, last_log_time = done, now
                        logger.info(
                            "Statistik-Import: %d von %d Dateien (%.0f s)",
                            done,
                            total,
                            time.monotonic() - started,
                        )
            if batch:
                done += self._flush(batch)
                self.progress = (done, total)
            if self.stop.is_set():
                return self.stats
            self.db.set_meta("import_complete", "1")
            if self.db.get_meta("import_completed_at") is None:
                self.db.set_meta("import_completed_at", repr(time.time()))
            if total:
                logger.info(
                    "Statistik-Import fertig: %d Dateien (%d ok, %d übersprungen, "
                    "%d Fehler), %d Punkte-Einträge, %d ins Archiv",
                    self.stats["files"],
                    self.stats["ok"],
                    self.stats["skipped"],
                    self.stats["errors"],
                    self.stats["series"],
                    self.stats["archived"],
                )
            if self.pack:
                self.pack_and_clean()
            return self.stats
        finally:
            self.lock.release()

    def _await_follows(self):
        waited = 0.0
        while waited < FOLLOW_WAIT_SECONDS and not self.stop.is_set():
            if self.followers()[0]:
                return
            self.stop.wait(1.0)
            waited += 1.0

    # -- files -------------------------------------------------------------
    def _read(self, name):
        path = os.path.join(self.folder, name)
        from TwitchChannelPointsMiner.classes.Settings import ANALYTICS_FILE_MUTEX

        with ANALYTICS_FILE_MUTEX:
            with open(path, "rb") as handle:
                return handle.read()

    def _flush(self, batch):
        known, wanted = self.followers()
        wanted = {adb.clean_login(login) for login in wanted}
        results = []
        for name, size, mtime in batch:
            try:
                raw = self._read(name)
            except FileNotFoundError:
                continue
            except OSError as error:
                results.append((name, size, mtime, "error", f"read: {error}", None))
                continue
            try:
                data = json.loads(raw.decode("utf-8-sig"))
                if name in DOC_FILES:
                    if not isinstance(data, (dict, list)):
                        raise ValueError("not JSON data")
                    parsed = ("doc", DOC_FILES[name], data)
                else:
                    parsed = ("channel", login_of(name), parse_payload(data))
            except (ValueError, UnicodeDecodeError) as error:
                results.append((name, size, mtime, "error", f"unreadable: {error}", None))
                continue
            results.append((name, size, mtime, "parsed", None, parsed))
        with self.db.transaction() as conn:
            now = time.time()
            for name, size, mtime, status, note, parsed in results:
                self.stats["files"] += 1
                if status == "error":
                    self.stats["errors"] += 1
                    logger.warning("Statistik-Import: %s übersprungen (%s)", name, note)
                    self._record(conn, name, size, mtime, "error", note, now)
                    continue
                if parsed[0] == "doc":
                    existing = conn.execute(
                        "SELECT 1 FROM eranio_docs WHERE name = ?", (parsed[1],)
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            "INSERT INTO eranio_docs (name, body, updated_at) "
                            "VALUES (?, ?, ?)",
                            (parsed[1], json.dumps(parsed[2], ensure_ascii=False), now),
                        )
                    self.stats["ok"] += 1
                    self._record(conn, name, size, mtime, "ok", "doc", now)
                    continue
                login = parsed[1]
                series, annotations, streak, invalid = parsed[2]
                self.stats["invalid_entries"] += invalid
                note = f"invalid entries: {invalid}" if invalid else None
                if name.endswith(BAK_SUFFIX) and (
                    os.path.exists(os.path.join(self.folder, login + ".json"))
                    or conn.execute(
                        "SELECT 1 FROM eranio_import_files WHERE name = ?",
                        (login + ".json",),
                    ).fetchone()
                ):
                    self.stats["skipped"] += 1
                    self._record(
                        conn, name, size, mtime, "skipped", "newer file exists", now
                    )
                    continue
                only_streak = streak and not series and not annotations
                if only_streak and known and login not in wanted:
                    adb_payload = [
                        {"x": adb.number_out(x), "y": adb.number_out(y), **(extra or {})}
                        for x, y, extra in streak
                    ]
                    conn.execute(
                        "INSERT INTO eranio_archive (kind, login, payload, reason, "
                        "archived_at, source) VALUES ('streak', ?, ?, ?, ?, 'import')",
                        (
                            login,
                            adb.dump(adb_payload),
                            "import_streak_not_followed",
                            now,
                        ),
                    )
                    self.stats["archived"] += 1
                    self.stats["ok"] += 1
                    self._record(conn, name, size, mtime, "ok", "archived", now)
                    continue
                if not (series or annotations or streak):
                    self.stats["skipped"] += 1
                    self._record(conn, name, size, mtime, "skipped", "no entries", now)
                    continue
                for x, y, z, extra in series:
                    adb.insert_series(conn, login, x, y, z, extra)
                for x, entry in annotations:
                    adb.insert_annotation(conn, login, x, entry)
                for x, y, extra in streak:
                    adb.insert_streak(conn, login, x, y, extra)
                conn.execute(
                    "INSERT OR IGNORE INTO eranio_channels (login, updated_at) "
                    "VALUES (?, ?)",
                    (login, now),
                )
                adb.recount_channel(conn, login)
                adb.refresh_channel(conn, login, now)
                self.stats["series"] += len(series)
                self.stats["annotations"] += len(annotations)
                self.stats["streak"] += len(streak)
                self.stats["ok"] += 1
                self._record(conn, name, size, mtime, "ok", note, now)
        return len(batch)

    @staticmethod
    def _record(conn, name, size, mtime, status, note, now):
        conn.execute(
            "INSERT INTO eranio_import_files (name, size, mtime, status, note, "
            "imported_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
            "size = excluded.size, mtime = excluded.mtime, status = excluded.status, "
            "note = excluded.note, imported_at = excluded.imported_at",
            (name, size, mtime, status, note, now),
        )

    # -- packing -----------------------------------------------------------
    def pack_and_clean(self):
        """Pack the imported old files, read the archive back, compare, and
        only then remove the single files."""

        state = self.db.import_state()
        names = []
        for name, (_size, _mtime, status) in state.items():
            if status in ("ok", "skipped") and os.path.isfile(
                os.path.join(self.folder, name)
            ):
                names.append(name)
        if not names:
            return None
        names.sort()
        directory = os.path.join(self.folder, ARCHIVE_DIR)
        os.makedirs(directory, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d")
        target = os.path.join(directory, f"{stamp}.tar.gz")
        counter = 1
        while os.path.exists(target):
            counter += 1
            target = os.path.join(directory, f"{stamp}-{counter}.tar.gz")
        temporary = target + ".part"
        packed = {}
        try:
            # dereference: Hardlinks werden sonst als Link-Eintrag mit Größe 0 gepackt
            with tarfile.open(
                temporary, "w:gz", compresslevel=6, dereference=True
            ) as archive:
                for name in names:
                    if self.stop.is_set():
                        raise InterruptedError
                    path = os.path.join(self.folder, name)
                    try:
                        info = os.stat(path)
                        with open(path, "rb") as handle:
                            reader = HashingReader(handle)
                            tar_info = archive.gettarinfo(path, arcname=name)
                            archive.addfile(tar_info, fileobj=reader)
                    except OSError as error:
                        logger.warning("Statistik-Archiv: %s nicht gepackt (%s)", name, error)
                        continue
                    packed[name] = (
                        info.st_size,
                        info.st_mtime,
                        reader.digest.hexdigest(),
                        tar_info.size,
                    )
            if not self._verify(temporary, packed):
                logger.error(
                    "Statistik-Archiv %s stimmt nicht mit den Dateien überein: "
                    "die Einzeldateien bleiben liegen",
                    temporary,
                )
                self._discard(temporary)
                return None
            os.replace(temporary, target)
        except InterruptedError:
            self._discard(temporary)
            return None
        except Exception:
            logger.exception("Statistik-Archiv konnte nicht erstellt werden")
            self._discard(temporary)
            return None
        removed = 0
        for index, (name, (size, mtime, _digest, _packed_size)) in enumerate(
            sorted(packed.items())
        ):
            path = os.path.join(self.folder, name)
            try:
                info = os.stat(path)
                if info.st_size != size or abs(info.st_mtime - mtime) > 1e-6:
                    continue
                os.remove(path)
                removed += 1
            except OSError:
                continue
            if index % 500 == 499:
                time.sleep(0.02)
        self.db.set_meta("import_archive", os.path.basename(target))
        logger.info(
            "Statistik-Archiv %s: %d Dateien gepackt und geprüft, %d Einzeldateien entfernt",
            target,
            len(packed),
            removed,
        )
        return target

    @staticmethod
    def _discard(path):
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _verify(path, packed):
        seen = set()
        with tarfile.open(path, "r:gz") as archive:
            for member in archive:
                expected = packed.get(member.name)
                if expected is None or member.size != expected[3]:
                    return False
                digest = hashlib.sha256()
                handle = archive.extractfile(member)
                while True:
                    chunk = handle.read(1 << 20)
                    if not chunk:
                        break
                    digest.update(chunk)
                if digest.hexdigest() != expected[2]:
                    return False
                seen.add(member.name)
        return seen == set(packed)

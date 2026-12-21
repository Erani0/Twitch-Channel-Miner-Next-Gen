"""Aufräumen beim Start.

Läuft einmal beim Start, nach den Startprüfungen und vor dem Miner, für alle
Installationen (auch ältere nach dem Update). Es tut zwei Dinge und bricht den
Start nie ab:

1. Code-Reste: Dateien und Ordner in ``TwitchChannelPointsMiner/`` und
   ``assets/``, die nicht zum aktuellen Code gehören, werden entfernt.
   Maßgeblich ist die Vereinigung aus der beim Build erzeugten Liste
   ``eranio/code_manifest.txt`` und (wenn Git benutzbar ist) ``git ls-files``.
   Die Vereinigung ist die sichere Wahl: eine veraltete Liste kann höchstens
   etwas liegen lassen, nie etwas Gebrauchtes löschen, und ohne Git (oder bei
   Git-Fehlern wie "dubious ownership") bleibt die Liste. Ordner mit nur
   ``__pycache__`` (Pakete ohne Quelltext) und ``.pyc`` ohne Quelltext gelten
   als Reste. Andere Ordner (analytics, logs, cookies, config, .local) werden
   nie angefasst.
2. Alte Sicherungsdateien im Hauptordner und in ``config/`` werden einmalig in
   ein Archiv gepackt (``config/_archiv/alte-sicherungen-<zeit>.tar.gz``), das
   Archiv wird zurückgelesen und gegen die Dateien geprüft, erst dann werden
   sie entfernt. Die drei neuesten ``config.py``-Sicherungen und die
   Sicherung mit der höchsten Versionsnummer (Wiederherstellung der
   Migration) bleiben liegen.

``ERANIO_CLEANUP_DRYRUN=1`` schreibt nur ins Log. ``ERANIO_CLEANUP=0`` schaltet
das Aufräumen ab.
"""

import fnmatch
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

CODE_DIRS = ("TwitchChannelPointsMiner", "assets")
MANIFEST_RELATIVE = "TwitchChannelPointsMiner/eranio/code_manifest.txt"
MIN_ENTRIES = 50
# Laufzeitdateien im Code-Ordner, die erlaubt bleiben (Pfade ab Hauptordner,
# ein Eintrag mit "/" am Ende gilt für den ganzen Ordner). Zurzeit schreibt
# nichts zur Laufzeit in diese beiden Ordner.
RUNTIME_ALLOWED = ()
MAX_UNKNOWN_FILES = 60
KEEP_CONFIG_BACKUPS = 3
ARCHIVE_DIR = "_archiv"
BACKUP_PATTERNS = (
    "config.py.vor-*",
    "config.py.*.bak",
    "config.py.v*.bak",
    "config.py.eranio.bak",
    "drop_campaigns.json.vor-*",
    "run.py.v2-sicherung",
    "run.py.v2-sicherung.*",
    "*.pre-*",
)
# Diese Dateien braucht die Konfigurations-Prüfung als Merkzettel, sie bleiben.
BACKUP_EXCLUDE = ("*.late-imports.bak",)
PROTECTED_NAMES = ("config.py", "drop_campaigns.json", "run.py")
PYC_PATTERN = re.compile(r"^(?P<module>.+?)\.[A-Za-z]+-\d+(?:\.opt-\d)?\.pyc$")
VERSIONED_BACKUP = re.compile(r"^config\.py\.v(\d+)\.bak$")


# -- Liste der Code-Dateien -------------------------------------------------
def _usable(entries):
    return (
        entries is not None
        and len(entries) >= MIN_ENTRIES
        and "TwitchChannelPointsMiner/__init__.py" in entries
    )


def read_manifest(base):
    path = Path(base) / MANIFEST_RELATIVE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    entries = {
        line.strip().replace("\\", "/")
        for line in text.splitlines()
        if line.strip() and not line.startswith("#")
    }
    return entries


def git_tracked(base, dirs=CODE_DIRS):
    base = Path(base)
    if not (base / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={base.as_posix()}", "-C", str(base),
             "ls-files", "-z", "--", *dirs],
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    return {
        item.decode("utf-8", "replace")
        for item in result.stdout.split(b"\0")
        if item
    }


def allowed_files(base):
    """(Menge erlaubter Pfade, Quellen) oder (None, Grund)."""

    sources = []
    allowed = set()
    manifest = read_manifest(base)
    if _usable(manifest):
        allowed |= manifest
        sources.append("Liste")
    tracked = git_tracked(base)
    if _usable(tracked):
        allowed |= tracked
        sources.append("Git")
    if not sources:
        return None, "weder Liste noch Git liefern einen brauchbaren Stand"
    return allowed, "+".join(sources)


def _private_entries(base):
    """Pfade, die nie veröffentlicht werden (tools/publish/private-paths.txt, fehlt im öffentlichen Stand)."""

    path = Path(base) / "tools" / "publish" / "private-paths.txt"
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    return entries


def public_files(base, files):
    """Dateien ohne private Pfade, damit die Liste keine Namen privater Dateien verrät."""

    private = _private_entries(base)

    def is_private(name):
        for entry in private:
            if entry.endswith("/"):
                if name.startswith(entry):
                    return True
            elif name == entry or name.startswith(entry.rstrip("/") + "/"):
                return True
        return False

    return {name for name in files if not is_private(name)}


def write_manifest(base):
    """Schreibt die Liste aus ``git ls-files`` ohne private Pfade (für den Build und den Test)."""

    tracked = git_tracked(base)
    if not _usable(tracked):
        raise RuntimeError("git ls-files liefert keinen brauchbaren Stand")
    body = "\n".join(sorted(public_files(base, tracked) | {MANIFEST_RELATIVE})) + "\n"
    (Path(base) / MANIFEST_RELATIVE).write_text(body, encoding="utf-8", newline="\n")
    return len(tracked)


def _runtime_allowed(relative):
    for entry in RUNTIME_ALLOWED:
        if entry.endswith("/"):
            if relative.startswith(entry):
                return True
        elif relative == entry:
            return True
    return False


# -- Code-Reste ---------------------------------------------------------------
def _scan(base, relative, allowed):
    """(hat_erlaubtes, Dateien, Ordner) unterhalb von ``relative``."""

    directory = Path(base) / relative
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return True, [], []  # unlesbar: nichts anfassen
    has = False
    files, dirs, pycache, subdirs = [], [], None, []
    for entry in entries:
        child = f"{relative}/{entry.name}"
        if entry.is_symlink():
            has = True  # Links bleiben, der Ordner darum auch
        elif entry.is_dir(follow_symlinks=False):
            if entry.name == "__pycache__":
                pycache = entry
            else:
                subdirs.append(child)
        elif child in allowed or _runtime_allowed(child):
            has = True
        else:
            files.append(child)
    sub_results = []
    for child in subdirs:
        child_has, child_files, child_dirs = _scan(base, child, allowed)
        has = has or child_has
        sub_results.append((child, child_has, child_files, child_dirs))
    if not has:
        return False, [], [relative]
    for child, child_has, child_files, child_dirs in sub_results:
        files.extend(child_files)
        dirs.extend(child_dirs)
    if pycache is not None:
        try:
            for item in os.scandir(pycache.path):
                found = PYC_PATTERN.match(item.name)
                if (
                    found
                    and item.is_file(follow_symlinks=False)
                    and not os.path.exists(directory / f"{found.group('module')}.py")
                ):
                    files.append(f"{relative}/__pycache__/{item.name}")
        except OSError:
            pass
    return True, files, dirs


def find_code_leftovers(base, allowed):
    """(Dateien, Ordner, Hinweis): was zu entfernen wäre. Eine Wurzel ohne
    jede erlaubte Datei oder mit unplausibel vielen Funden bleibt unberührt."""

    files, dirs, notes = [], [], []
    for root in CODE_DIRS:
        if not (Path(base) / root).is_dir():
            continue
        has, root_files, root_dirs = _scan(base, root, allowed)
        if not has:
            notes.append(f"{root}: keine bekannte Datei, nichts angefasst")
            continue
        unknown = [name for name in root_files if "/__pycache__/" not in name]
        for name in root_dirs:
            for folder, subs, names in os.walk(Path(base) / name):
                subs[:] = [d for d in subs if d != "__pycache__"]
                unknown.extend(names)
        if len(unknown) > MAX_UNKNOWN_FILES:
            notes.append(
                f"{root}: {len(unknown)} unbekannte Dateien, das ist unplausibel, nichts angefasst"
            )
            continue
        files.extend(root_files)
        dirs.extend(root_dirs)
    return sorted(files), sorted(dirs), notes


# -- alte Sicherungen --------------------------------------------------------------
def _is_backup(name):
    if name.startswith(".") or name in PROTECTED_NAMES:
        return False
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in BACKUP_EXCLUDE):
        return False
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in BACKUP_PATTERNS)


def find_old_backups(base):
    """(zu archivieren, behalten) als Listen von Pfaden relativ zum Hauptordner."""

    base = Path(base)
    candidates = []
    for folder in (base, base / "config"):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            path = folder / name
            if _is_backup(name) and path.is_file() and not path.is_symlink():
                candidates.append(path)
    config_present = (base / "config" / "config.py").is_file()
    keep = []
    rest = []
    for path in candidates:
        if path.name.startswith("run.py.v2-sicherung") and not config_present:
            keep.append(path)  # ohne config.py ist sie die Quelle der Einstellungen
        else:
            rest.append(path)
    config_backups = sorted(
        (p for p in rest if p.name.startswith("config.py.")),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    keep_set = set(config_backups[:KEEP_CONFIG_BACKUPS])
    versioned = [p for p in rest if VERSIONED_BACKUP.match(p.name)]
    if versioned:
        keep_set.add(max(versioned, key=lambda p: int(VERSIONED_BACKUP.match(p.name).group(1))))
    keep.extend(sorted(keep_set))
    pack = sorted(p for p in rest if p not in keep_set)
    rel = lambda p: p.relative_to(base).as_posix()  # noqa: E731
    return [rel(p) for p in pack], [rel(p) for p in keep]


def _sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pack_and_verify(base, names, target):
    """Packt die Dateien nach ``target``, liest das Archiv zurück und prüft
    jede Datei (Größe und SHA-256). Gibt True zurück, wenn alles stimmt; sonst
    bleibt kein Archiv liegen."""

    target = Path(target)
    temporary = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(temporary, "w:gz") as archive:
            for name in names:
                archive.add(Path(base) / name, arcname=name, recursive=False)
        with tarfile.open(temporary, "r:gz") as archive:
            members = {m.name: m for m in archive.getmembers()}
            if set(members) != set(names):
                raise ValueError("Archiv enthält nicht genau die Dateien")
            for name in names:
                source = Path(base) / name
                reader = archive.extractfile(members[name])
                digest = hashlib.sha256()
                size = 0
                for chunk in iter(lambda: reader.read(1 << 20), b""):
                    digest.update(chunk)
                    size += len(chunk)
                if size != source.stat().st_size or digest.hexdigest() != _sha(source):
                    raise ValueError(f"Prüfung fehlgeschlagen: {name}")
        os.replace(temporary, target)
        return True
    except Exception as error:
        logger.warning("Aufräumen: Archiv nicht angelegt (%s), nichts entfernt", error)
        try:
            os.remove(temporary)
        except OSError:
            pass
        return False


# -- Ablauf -----------------------------------------------------------------------
def _names(items, limit=12):
    shown = ", ".join(items[:limit])
    more = len(items) - limit
    return shown + (f" und {more} weitere" if more > 0 else "")


def run(base=None, dry_run=None, now=None):
    """Führt das Aufräumen aus; gibt eine Zusammenfassung (dict) zurück und
    wirft nie."""

    summary = {"dry_run": False, "files": [], "dirs": [], "archived": [], "kept": []}
    try:
        base = Path(base) if base else Path(__file__).resolve().parents[2]
        if dry_run is None:
            dry_run = os.environ.get("ERANIO_CLEANUP_DRYRUN", "").strip() == "1"
        summary["dry_run"] = dry_run
        label = "Probelauf, nichts wird entfernt: " if dry_run else ""
        _code(base, dry_run, label, summary)
        _backups(base, dry_run, label, summary, now)
    except Exception:
        logger.warning("Aufräumen beim Start fehlgeschlagen, der Start geht weiter", exc_info=True)
    return summary


def _code(base, dry_run, label, summary):
    try:
        allowed, source = allowed_files(base)
        if allowed is None:
            logger.info("Aufräumen Code: übersprungen (%s)", source)
            return
        files, dirs, notes = find_code_leftovers(base, allowed)
        for note in notes:
            logger.warning("Aufräumen Code: %s", note)
        summary["files"], summary["dirs"] = files, dirs
        if not files and not dirs:
            return
        removed_files = removed_dirs = 0
        if not dry_run:
            for name in files:
                try:
                    os.remove(Path(base) / name)
                    removed_files += 1
                except OSError as error:
                    logger.warning("Aufräumen: %s nicht entfernt (%s)", name, error)
            for name in dirs:
                shutil.rmtree(Path(base) / name, ignore_errors=True)
                removed_dirs += 0 if (Path(base) / name).exists() else 1
        else:
            removed_files, removed_dirs = len(files), len(dirs)
        logger.info(
            "%sAufräumen Code (%s): %d Dateien und %d Ordner ohne Bezug zum aktuellen Code %s",
            label, source, removed_files, removed_dirs,
            "gefunden" if dry_run else "entfernt",
        )
        if dirs:
            logger.info("Aufräumen Code, Ordner: %s", _names(dirs))
        if files:
            logger.info("Aufräumen Code, Dateien: %s", _names(files))
    except Exception:
        logger.warning("Aufräumen Code fehlgeschlagen", exc_info=True)


def _backups(base, dry_run, label, summary, now):
    try:
        pack, keep = find_old_backups(base)
        summary["kept"] = keep
        if not pack:
            return
        summary["archived"] = pack
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now or time.time()))
        target = Path(base) / "config" / ARCHIVE_DIR / f"alte-sicherungen-{stamp}.tar.gz"
        if dry_run:
            logger.info(
                "%sAufräumen Sicherungen: %d Dateien würden nach %s gepackt und entfernt, %d bleiben: %s",
                label, len(pack), target.relative_to(base).as_posix(), len(keep), _names(pack),
            )
            return
        counter = 1
        while target.exists():
            target = target.with_name(f"alte-sicherungen-{stamp}-{counter}.tar.gz")
            counter += 1
        if not pack_and_verify(base, pack, target):
            summary["archived"] = []
            return
        removed = []
        for name in pack:
            try:
                os.remove(Path(base) / name)
                removed.append(name)
            except OSError as error:
                logger.warning("Aufräumen: %s nicht entfernt (%s)", name, error)
        logger.info(
            "Aufräumen Sicherungen: %d Dateien in %s gepackt (geprüft) und entfernt, %d bleiben liegen: %s",
            len(removed), target.relative_to(base).as_posix(), len(keep), _names(removed),
        )
    except Exception:
        logger.warning("Aufräumen Sicherungen fehlgeschlagen", exc_info=True)


def start_hook():
    """Aufruf aus dem Start des Miners (nie in Tests und nie wenn abgeschaltet)."""

    if os.environ.get("ERANIO_CLEANUP", "1").strip() == "0":
        return None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return run()


if __name__ == "__main__":  # Liste neu schreiben: python -m ...cleanup --write-manifest
    import sys

    root = Path(__file__).resolve().parents[2]
    if "--write-manifest" in sys.argv:
        print(f"{write_manifest(root)} Einträge geschrieben")
    elif "--check-manifest" in sys.argv:
        tracked = git_tracked(root)
        listed = read_manifest(root)
        ok = tracked is not None and listed is not None and (
            (public_files(root, tracked) | {MANIFEST_RELATIVE}) == listed
        )
        print("Liste aktuell" if ok else "Liste veraltet: python -m TwitchChannelPointsMiner.eranio.cleanup --write-manifest")
        sys.exit(0 if ok else 1)
    else:
        logging.basicConfig(level=logging.INFO)
        run(root)

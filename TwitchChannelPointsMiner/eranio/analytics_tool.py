"""Command line for the statistics database.

    python -m TwitchChannelPointsMiner.eranio.analytics_tool status  <analytics folder>
    python -m TwitchChannelPointsMiner.eranio.analytics_tool import  <analytics folder>
    python -m TwitchChannelPointsMiner.eranio.analytics_tool export  <analytics folder>
    python -m TwitchChannelPointsMiner.eranio.analytics_tool restore-json <analytics folder> [--overwrite]
    python -m TwitchChannelPointsMiner.eranio.analytics_tool restore-db <analytics folder> <_export/vor-schema-....sqlite3>
    python -m TwitchChannelPointsMiner.eranio.analytics_tool load-export <analytics folder> <file.json.gz>

``restore-json`` is the way back to ``storage = "json"``: it writes the old
``<channel>.json`` files from the database (existing files stay unless
``--overwrite``).  Stop the miner first.
"""

import argparse
import os
import sys

from TwitchChannelPointsMiner.eranio import analytics_db as adb
from TwitchChannelPointsMiner.eranio import analytics_export, analytics_import


def _open(folder):
    return adb.AnalyticsDB(os.path.join(folder, adb.FILE_NAME)).open()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="analytics_tool")
    parser.add_argument(
        "command", choices=("status", "import", "export", "restore-json", "load-export", "restore-db")
    )
    parser.add_argument("folder")
    parser.add_argument("file", nargs="?")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    folder = os.path.abspath(args.folder)
    if not os.path.isdir(folder):
        print(f"Ordner nicht gefunden: {folder}")
        return 2
    if args.command == "restore-db":
        from TwitchChannelPointsMiner.eranio import analytics_schema

        if not args.file:
            print("Datei fehlt")
            return 2
        target = analytics_schema.restore_database(
            os.path.join(folder, adb.FILE_NAME), os.path.abspath(args.file)
        )
        print(f"Datenbank wiederhergestellt: {target}")
        return 0
    database = _open(folder)
    try:
        if args.command == "status":
            print(f"Datenbank: {database.path}")
            print(f"Kanäle: {database.count('eranio_channels')}")
            print(f"Punkte-Einträge: {database.count('eranio_series')}")
            print(f"Streak-Einträge: {database.count('eranio_streak')}")
            print(f"Archiv: {database.archive_counts()}")
            print(f"Import vollständig: {database.get_meta('import_complete') == '1'}")
            print(f"Archiv der alten Dateien: {database.get_meta('import_archive')}")
        elif args.command == "import":
            followed, configured = database.follow_state()
            known = bool(followed or configured)
            importer = analytics_import.Importer(
                database,
                folder,
                followers=lambda: (known, followed | configured),
            )
            importer._wait_for_follows = False
            importer.run()
            print(dict(importer.stats))
        elif args.command == "export":
            print(analytics_export.export_all(database, folder, os.path.basename(folder)))
        elif args.command == "restore-json":
            count = analytics_export.restore_json_files(database, folder, args.overwrite)
            print(f"{count} Dateien geschrieben")
        else:
            if not args.file:
                print("Datei fehlt")
                return 2
            print(f"{analytics_export.load_export(database, args.file)} Kanäle gelesen")
    finally:
        database.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

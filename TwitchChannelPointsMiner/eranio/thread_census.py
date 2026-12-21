"""Thread-Zaehlung zur Fehlersuche: alle 10 Minuten eine Logzeile mit der Zahl der Threads je Art.

Ein einzelner Daemon-Thread, nur lesend. Namen werden ohne Ziffern und Kanalnamen gruppiert,
damit die Zeile kurz bleibt (z. B. "online-check" statt "online-check-<kanal>").
"""

import logging
import re
import threading
import time
from collections import Counter

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 600
_started = False
_lock = threading.Lock()


def group_name(name: str) -> str:
    """Art des Threads: bei "Thread-12 (run_forever)" die Funktion in Klammern,
    sonst der Name ohne letzten Teil nach "-" (Kanalname) und ohne Ziffern."""
    m = re.search(r"\(([^)]+)\)", name)
    if m:
        return m.group(1)
    if "-" in name:
        name = name.rsplit("-", 1)[0]
    return re.sub(r"\d+", "#", name).strip() or "?"


def census() -> str:
    counts = Counter(group_name(t.name) for t in threading.enumerate())
    total = sum(counts.values())
    top = ", ".join(f"{name}: {n}" for name, n in counts.most_common(12))
    return f"Threads gesamt {total} ({top})"


def _loop() -> None:
    while True:
        time.sleep(INTERVAL_SECONDS)
        try:
            logger.info("Thread-Zaehlung: %s", census())
        except Exception:
            pass


def start() -> None:
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="thread-census", daemon=True).start()

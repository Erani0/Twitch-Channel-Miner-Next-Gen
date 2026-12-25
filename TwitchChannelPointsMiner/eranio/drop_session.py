"""Keeps the drop channel the one that was opened last.

Twitch counts drop and badge minutes for one stream of the account. When
another channel is opened next to it (a streak channel for example), the
minutes of the drop channel stop. So the drop channel is opened again one
round after a new channel appeared beside it.
"""

import logging
import threading

logger = logging.getLogger(__name__)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.beside = set()
        self.due = None


STATE = State()


def refresh(watchers, watching, drop_channels):
    """Returns the channel that was opened again, else None."""
    with STATE.lock:
        drop = drop_channels[0] if len(drop_channels) == 1 else None
        beside = {name for name in watching if name != drop}
        fresh = beside - STATE.beside
        STATE.beside = beside
        due, STATE.due = STATE.due, None
        if drop is None:
            return None
        if fresh:
            STATE.due = drop
            return None
        if due != drop:
            return None
    watcher = (watchers or {}).get(drop)
    if watcher is None or not watcher.restart_session():
        with STATE.lock:
            STATE.due = drop
        return None
    logger.info("Drops: %s neu geöffnet, damit die Minuten dort zählen", drop)
    return drop

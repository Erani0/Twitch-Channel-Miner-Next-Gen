"""The channels the account follows, loaded from Twitch.

Loaded at the start and then every 6 hours in its own thread; a failed
request keeps the old list.  Channels fixed in the config count like followed
ones.  Every decision about streak history, the dashboard list and the Excel
list asks ``wants`` / ``is_wanted`` here.

Without ``start`` (tests, tools) nothing is filtered: ``wants`` answers True.
"""

import logging
import threading
import time

from TwitchChannelPointsMiner.eranio import analytics_store as store

logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 6 * 3600
START_POLL_SECONDS = 5


class FollowState:
    def __init__(self):
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.reset()

    def reset(self):
        self.stop.set()
        thread = getattr(self, "thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        self.enabled = False
        self.known = False
        self.followed = set()
        self.configured = set()
        self.synced_at = None
        self.thread = None
        self.stop = threading.Event()


STATE = FollowState()


def known():
    return STATE.enabled and STATE.known


def wanted_logins():
    with STATE.lock:
        return set(STATE.followed) | set(STATE.configured)


def configured_logins():
    with STATE.lock:
        return set(STATE.configured)


def is_wanted(login):
    login = str(login or "").strip().lower()
    with STATE.lock:
        return login in STATE.followed or login in STATE.configured


def wants(streamer):
    """Whether streak history, dashboard and Excel list take this channel."""

    if not STATE.enabled:
        return True
    if (
        getattr(streamer, "from_followers", False) is True
        or getattr(streamer, "explicitly_configured", False) is True
    ):
        return True
    return is_wanted(getattr(streamer, "username", ""))


def _configured_logins(miner):
    return {
        str(s.username).lower()
        for s in list(getattr(miner, "streamers", []) or [])
        if getattr(s, "explicitly_configured", False) is True
    }


def load_stored():
    """The list of the previous run, until the first load succeeds."""

    if not store.uses_db():
        return
    try:
        followed, configured = store.STATE.db.follow_state()
    except Exception:
        return
    with STATE.lock:
        if not STATE.known and followed:
            STATE.followed |= followed
            STATE.configured |= configured
            STATE.known = True


def sync_once(miner, now=None):
    """One load.  Returns True when the list was replaced."""

    from TwitchChannelPointsMiner.classes.Settings import FollowersOrder
    from TwitchChannelPointsMiner.eranio import export

    now = time.time() if now is None else now
    order = export.STATE.follow_order
    order = order if order is not None else FollowersOrder.ASC
    try:
        logins = miner.twitch.get_followers(order=order, none_on_error=True)
    except Exception as error:
        logger.warning("Follow-Liste nicht geladen, die alte bleibt: %s", error)
        return False
    if logins is None:
        logger.warning("Follow-Liste nicht geladen, die alte bleibt")
        return False
    logins = {str(login).lower() for login in logins if login}
    configured = _configured_logins(miner)
    with STATE.lock:
        if not logins and STATE.followed:
            logger.warning("Follow-Liste kam leer zurück, die alte bleibt")
            return False
    dates = {}
    for login, value in (export.STATE.follow_dates or {}).items():
        if value is not None:
            dates[str(login).lower()] = str(value)
    if store.uses_db():
        try:
            store.STATE.db.replace_follows(logins, configured, dates, now)
        except Exception:
            logger.warning("Follow-Liste nicht gespeichert", exc_info=True)
    with STATE.lock:
        STATE.followed = logins
        STATE.configured = configured
        STATE.known = True
        STATE.synced_at = now
    logger.info(
        "Follow-Liste geladen: %d gefolgt, %d fest eingetragen",
        len(logins),
        len(configured),
    )
    return True


def start(miner):
    if STATE.thread is not None and STATE.thread.is_alive():
        return
    STATE.stop = threading.Event()
    STATE.enabled = True
    load_stored()
    stop = STATE.stop

    def loop():
        while not stop.wait(START_POLL_SECONDS):
            if miner.running and len(miner.streamers) > 0:
                break
        else:
            return
        while True:
            try:
                sync_once(miner)
            except Exception:
                logger.debug("Follow-Abgleich fehlgeschlagen", exc_info=True)
            if stop.wait(SYNC_INTERVAL_SECONDS):
                return

    STATE.thread = threading.Thread(target=loop, name="Follow list", daemon=True)
    STATE.thread.start()

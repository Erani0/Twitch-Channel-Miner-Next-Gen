"""Credited drops kept for good, and a quiet log for unlinked game accounts.

Credited drops: the base journal (``history/journal.py``) is told about every drop
Twitch accepted (``Journal.record_drop``), also the awarded game event drops with
the time Twitch gives (``claimed_at``).  ``install`` wraps that one method; the
original always runs first and its result is returned.  Each drop is written once
per ``campaign:drop`` into ``eranio_drops_claimed`` (the overview and the Gotify
summaries count from there).  Drops Twitch said were claimed before
(``already_claimed``) have no known time and are not written.  Nothing here runs in
the minute watcher.

Log: the warning "Can't claim Drops from ...: link your game account" comes back
over and over.  A filter on the logger of ``classes/Twitch.py`` makes it an INFO
line and lets it through once per campaign and day.  When the drop pick falls on a
campaign whose game account is not linked, one short line names the games.
"""

import logging
import re
import threading
import time

logger = logging.getLogger(__name__)

TWITCH_LOGGER = "TwitchChannelPointsMiner.classes.Twitch"
LINK_WARNING = re.compile(r"^Can't claim Drops from \"(?P<campaign>.*?)\" \((?P<game>.*?)\): link your game account")
BADGE_WORD = re.compile(r"\bbadges?\b", re.IGNORECASE)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.installed = False
        self.filter = None
        self.seen = {}
        self.noted_games = frozenset()
        self.miner = None


STATE = State()


def _database():
    try:
        from TwitchChannelPointsMiner.eranio import analytics_store

        return analytics_store.STATE.db
    except Exception:
        return None


def _badge_names():
    twitch = getattr(STATE.miner, "twitch", None)
    names = getattr(twitch, "available_badge_names", None)
    if isinstance(names, (set, frozenset, list, tuple)):
        return {str(name).lower() for name in names}
    return set()


def typed_badge(drop_id, campaign_id=None):
    """Twitch's own type (benefit distributionType BADGE) from the known campaign
    views: True or False when the drop is known, None when it is not."""

    try:
        from TwitchChannelPointsMiner.eranio import drops

        views = list(getattr(drops.STATE, "views", None) or [])
    except Exception:
        return None
    found = None
    for view in views:
        if campaign_id and str(getattr(view, "id", "")) != str(campaign_id):
            continue
        for drop in getattr(view, "drops", None) or []:
            if str(getattr(drop, "id", "")) == str(drop_id):
                if getattr(drop, "badge", False) is True:
                    return True
                found = False
    return found


def is_badge(name, benefits, campaign, drop_id=None, campaign_id=None):
    """Order: Twitch's type, then the miner's badge list, the word only as last resort."""

    typed = typed_badge(drop_id, campaign_id) if drop_id else None
    if typed is True:
        return True
    texts = [name] + list(benefits or [])
    known = _badge_names()
    if any(isinstance(t, str) and t.lower() in known for t in texts):
        return True
    if typed is False:
        return False
    return any(isinstance(t, str) and BADGE_WORD.search(t) for t in texts + [campaign])


def record(drop_id, name=None, benefits=None, campaign=None, campaign_id=None, game=None,
           already_claimed=False, claimed_at=None, now=None):
    """Writes one credited drop; False when nothing was written."""

    db = _database()
    drop_id = str(drop_id or "").strip()
    if db is None or not drop_id or already_claimed is True:
        return False
    now = time.time() if now is None else now
    when = claimed_at if isinstance(claimed_at, (int, float)) and 0 < claimed_at <= now else now
    label = name if isinstance(name, str) and name.strip() else next(
        (b for b in benefits or [] if isinstance(b, str) and b.strip()), None
    )
    badge = is_badge(name, benefits, campaign, drop_id, campaign_id)
    if badge and isinstance(benefits, (list, tuple)):
        label = next((b for b in benefits if isinstance(b, str) and b.strip()), label)
    game = game if isinstance(game, str) and game.strip() and game.lower() != "unknown" else None
    written = db.drop_claimed(campaign_id, drop_id, label, game, badge, when)
    try:
        from TwitchChannelPointsMiner.eranio import drop_archive

        drop_archive.mark_known(drop_id)
    except Exception:
        pass
    return written


def install(miner=None):
    """Wraps ``Journal.record_drop`` once and puts the log filter in place."""

    if miner is not None:
        STATE.miner = miner
    with STATE.lock:
        if STATE.installed:
            return
        STATE.installed = True
    try:
        from TwitchChannelPointsMiner.history.journal import Journal

        original = Journal.record_drop
        if not getattr(original, "_eranio_claimed", False):
            def record_drop(self, drop_id, claim_key, *args, **kwargs):
                result = original(self, drop_id, claim_key, *args, **kwargs)
                try:
                    record(
                        drop_id,
                        name=kwargs.get("name"),
                        benefits=kwargs.get("benefits"),
                        campaign=kwargs.get("campaign"),
                        campaign_id=kwargs.get("campaign_id"),
                        game=kwargs.get("game"),
                        already_claimed=kwargs.get("already_claimed", False),
                        claimed_at=kwargs.get("claimed_at"),
                    )
                except Exception:
                    logger.debug("Gutgeschriebener Drop nicht notiert", exc_info=True)
                return result

            record_drop._eranio_claimed = True
            record_drop._eranio_original = original
            Journal.record_drop = record_drop
    except Exception:
        logger.debug("Drop-Gutschriften nicht eingehängt", exc_info=True)
    install_filter()


# -- quiet log ------------------------------------------------------------------
class LinkWarningFilter(logging.Filter):
    """Unlinked-account warning: INFO, once per campaign and day."""

    def filter(self, record):
        try:
            found = LINK_WARNING.match(record.getMessage())
        except Exception:
            return True
        if not found:
            return True
        record.levelno = logging.INFO
        record.levelname = "INFO"
        key = f"linkwarn|{found.group('campaign')}|{time.strftime('%Y-%m-%d')}"
        return claim(key)


def claim(key, now=None):
    """True the first time a key is seen that day (kept in the database when there is one)."""

    now = time.time() if now is None else now
    db = _database()
    if db is not None:
        try:
            return db.notify_claim(key, "linkwarn", now)
        except Exception:
            pass
    with STATE.lock:
        if key in STATE.seen:
            return False
        STATE.seen = {k: v for k, v in STATE.seen.items() if now - v < 86400}
        STATE.seen[key] = now
        return True


def install_filter():
    logger_ = logging.getLogger(TWITCH_LOGGER)
    if STATE.filter is None:
        STATE.filter = LinkWarningFilter()
    if STATE.filter not in logger_.filters:
        logger_.addFilter(STATE.filter)


def note_pick(views, picked_id):
    """One line when the drop pick moves to games whose account is not linked."""

    picked = next((v for v in views if v.id == picked_id), None)
    if picked is None or picked.account_connected is not False:
        STATE.noted_games = frozenset()
        return None
    games = sorted({
        v.game_name for v in views
        if v.account_connected is False and v.is_earnable() and v.game_name
    } | {picked.game_name})
    games_key = frozenset(games)
    if games_key == STATE.noted_games:
        return None
    STATE.noted_games = games_key
    text = (
        "Keine anderen Drops verfügbar, schaue jetzt Drops, die ein verknüpftes "
        "Spielkonto brauchen: " + ", ".join(games)
    )
    logging.getLogger("TwitchChannelPointsMiner.eranio.drops").info(text, extra={"emoji": ":link:"})
    return text

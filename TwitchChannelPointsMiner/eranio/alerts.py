"""Three warnings that only report: streak in danger, badge not achievable, disk space.

Nothing here changes what the miner watches.  Every message has a stable key, so it is
sent once (also after a restart).  Called from the housekeeping loop, never from the
minute watcher.
"""

import logging
import os
import shutil
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

STREAK_MIN_LENGTH = 10
LIVE_SECONDS = 2 * 3600
BADGE_END_SECONDS = 24 * 3600
FREE_MIN_BYTES = 2 * 1024**3
GB = 1024**3
CHECK_SECONDS = 10 * 60


class State:
    def __init__(self):
        self.checked = 0.0


STATE = State()


def _miner():
    from TwitchChannelPointsMiner.eranio import watchdog

    return watchdog.STATE.miner


def streak_danger(streamers, now=None, tracks=None, known_length=None):
    """``[(login, length, hours)]`` of channels live for more than 2 hours whose
    streak of at least 10 is not credited for this stream yet."""

    from TwitchChannelPointsMiner.eranio import streak

    now = time.time() if now is None else now
    tracks = streak.STATE.tracks if tracks is None else tracks
    known_length = streak.STATE.known_length if known_length is None else known_length
    found = []
    for streamer in streamers:
        if getattr(streamer, "is_online", False) is not True:
            continue
        login = getattr(streamer, "username", None)
        track = tracks.get(login)
        if track is None or track.done:
            continue
        length = track.value if track.value is not None else known_length.get(login)
        since = getattr(streamer, "online_at", 0) or 0
        if not length or length < STREAK_MIN_LENGTH or not since or now - since <= LIVE_SECONDS:
            continue
        broadcast = getattr(getattr(streamer, "stream", None), "broadcast_id", None) or int(since)
        found.append((login, int(length), (now - since) / 3600, broadcast))
    return found


def check_streaks(now=None):
    from TwitchChannelPointsMiner.eranio import notify

    sent = 0
    miner = _miner()
    for login, length, hours, broadcast in streak_danger(list(getattr(miner, "streamers", None) or []), now):
        text = (
            f"{login} ist seit {hours:.1f} Stunden live, die Watch-Streak (Serie: {length} Streams) ist für diesen "
            "Stream noch nicht gutgeschrieben."
        )
        if notify.emit("streak_danger", text, key=f"streak_danger|{login}|{broadcast}"):
            sent += 1
    return sent


def badge_gone(views, now=None):
    """Open badge campaigns that cannot be finished any more or end within 24 hours:
    ``[(campaign id, text)]``."""

    from TwitchChannelPointsMiner.eranio import badge_news

    now = now or datetime.now(timezone.utc)
    found = []
    for view in views:
        try:
            drops = badge_news.badge_drops(view)
            if not drops:
                continue
            end = getattr(view, "end_at", None)
            left = (end - now).total_seconds() if end else None
            if left is not None and left <= 0:
                continue
            gone = view.unreachable(now)
            soon = left is not None and left < BADGE_END_SECONDS
            if not (gone or soon):
                continue
            names = ", ".join(str(d.benefit or d.name) for d in drops)
            reason = "nicht mehr schaffbar" if gone else "endet in weniger als 24 Stunden"
            found.append((str(view.id), f"Abzeichen {names} ({view.name}): {reason}."))
        except Exception:
            logger.debug("Abzeichen-Prüfung fehlgeschlagen", exc_info=True)
    return found


def check_badges(views=None, now=None):
    from TwitchChannelPointsMiner.eranio import drops, notify

    views = list(getattr(drops.STATE, "views", None) or []) if views is None else views
    sent = 0
    for campaign_id, text in badge_gone(views, now):
        if notify.emit("badge_gone", text, key=f"badge_gone|{campaign_id}"):
            sent += 1
    return sent


def folder_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def disk_problem(base, warn_gb, usage=None, size=folder_size):
    """Text when the free space is below 2 GB or logs plus databases exceed ``warn_gb``."""

    usage = usage or shutil.disk_usage(base)
    if usage.free < FREE_MIN_BYTES:
        return f"Im Miner-Ordner sind nur noch {usage.free / GB:.1f} GB frei."
    used = size(os.path.join(base, "logs")) + size(os.path.join(base, "analytics"))
    if used > warn_gb * GB:
        return f"Logs und Datenbank belegen zusammen {used / GB:.1f} GB (Grenze {warn_gb} GB)."
    return None


def check_disk(base=None, now=None):
    from TwitchChannelPointsMiner.eranio import dashboard, notify

    base = base or os.getcwd()
    text = disk_problem(base, dashboard.int_option("disk_warn_gb", 5, 1, 1000))
    if not text:
        return False
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() if now is None else now))
    return notify.emit("disk", text, key=f"disk|{day}")


def check(now=None):
    """Housekeeping entry: at most every 10 minutes, every part guarded."""

    now = time.time() if now is None else now
    if now - STATE.checked < CHECK_SECONDS:
        return
    STATE.checked = now
    for part in (check_streaks, check_badges, check_disk):
        try:
            part()
        except Exception:
            logger.debug("Warnung nicht geprüft: %s", part.__name__, exc_info=True)

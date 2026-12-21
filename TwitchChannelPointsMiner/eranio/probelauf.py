"""Dry run for the emergency: the real code paths with pretended states.

``python -m TwitchChannelPointsMiner.eranio.notify --probelauf --user <account>``

The points watchdog sees 60 minutes without WATCH credits at 2 watched channels (alarm),
the login is rejected, a streak is in danger, a badge cannot be finished, the disk is
nearly full.  The messages that come out of the real code are really sent, with
"[Probelauf]" in the title.  Nothing is kept: the sent keys stay in memory of this
process only (the database is not touched), and the state of every part is reset.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from TwitchChannelPointsMiner.eranio import alerts, notify, streak, watchdog

logger = logging.getLogger(__name__)


def pretend_watchdog(now):
    """60 minutes, 2 watched channels, no WATCH credit: two low verdicts give the alarm."""

    watchdog.STATE.reset()
    start = now - 90 * 60
    for minute in range(0, 71):
        watchdog.add_sample(start + minute * 60, 2)
    watchdog.step(start + 70 * 60)
    for minute in range(71, 81):
        watchdog.add_sample(start + minute * 60, 2)
    watchdog.step(start + 80 * 60)
    return watchdog.STATE.alarm


def pretend_login_rejected():
    from TwitchChannelPointsMiner.classes.Settings import Events

    record = logging.LogRecord("probelauf", logging.ERROR, __file__, 1, "Anmeldung abgelehnt", None, None)
    record.event = Events.CONFIGURATION
    record.force_alert = True
    notify.EventHandler().emit(record)


def pretend_streak(now):
    streamer = SimpleNamespace(
        username="probekanal", is_online=True, online_at=now - 3 * 3600, stream=SimpleNamespace(broadcast_id="probe")
    )
    track = SimpleNamespace(done=False, value=42)
    old_tracks = streak.STATE.tracks
    old_miner = watchdog.STATE.miner
    streak.STATE.tracks = {"probekanal": track}
    watchdog.STATE.miner = SimpleNamespace(streamers=[streamer])
    try:
        return alerts.check_streaks(now)
    finally:
        streak.STATE.tracks = old_tracks
        watchdog.STATE.miner = old_miner


def pretend_badge():
    end = datetime.now(timezone.utc) + timedelta(hours=5)
    drop = SimpleNamespace(benefit="Probe-Abzeichen", name="Probe", badge=True, is_claimed=False)
    view = SimpleNamespace(
        id="probe", name="Probe-Kampagne", end_at=end, catalog_badge=True,
        open_drops=lambda: [drop], unreachable=lambda now=None: False,
    )
    return alerts.check_badges([view])


def pretend_disk():
    text = "Im Miner-Ordner sind nur noch 0.5 GB frei (Probelauf)."
    return notify.emit("disk", text, key="disk|probelauf")


def run():
    """Returns ``(ok, text)``."""

    if not notify.configured():
        return False, "Adresse und Token fehlen."
    now = time.time()
    notify.STATE.probe = True
    notify.STATE.sent_keys.clear()
    try:
        results = {
            "Wächter-Alarm": pretend_watchdog(now),
            "Anmeldung ungültig": (pretend_login_rejected() or True),
            "Streak in Gefahr": pretend_streak(now) > 0,
            "Abzeichen": pretend_badge() > 0,
            "Speicherplatz": pretend_disk(),
        }
    finally:
        watchdog.STATE.reset()
        notify.STATE.probe = False
        notify.STATE.sent_keys.clear()
    lines = [f"{name}: {'gesendet' if ok else 'NICHT ausgelöst'}" for name, ok in results.items()]
    return all(results.values()), "\n".join(lines)

"""Points watchdog and the periodic housekeeping thread.

Checks whether WATCH credits arrive in proportion to what the miner is
watching.  The credits come from ``Streamer.update_history`` (wrapped here),
not from the log.

Rules (``evaluate``):

- Once a minute the number of channels that are live, watched and counted
  for points is sampled.  Twitch pays for at most two, so at most two count.
- Expected credits in the window (60 minutes) = counted channel minutes
  times ``RATE_PER_CHANNEL_HOUR`` (11 per hour, measured 10 to 12 minutes
  per credit) divided by 60.
- No judgement while less than 45 minutes of the window had a watched live
  channel, or while fewer than 3 credits were expected: without a live
  channel there is never an alarm.
- Low = fewer than 25 % of the expectation, good = at least 60 %.  Two
  evaluations in a row (10 minutes apart) decide: two low ones raise one
  alarm, two good ones clear it (one message each, per incident).  In
  between nothing changes, so it cannot flap.
- Optional: ``watchdog_restart`` (default off) asks for a restart once per
  incident, at most every 6 hours.

Nothing here runs in the minute watcher.  The loop is its own thread and all
network work goes through ``notify`` (queue and worker).
"""

import logging
import threading
import time
from collections import deque

from TwitchChannelPointsMiner.eranio import badge_news, daily_summary, notify

logger = logging.getLogger(__name__)

RATE_PER_CHANNEL_HOUR = 11.0
MAX_COUNTED_CHANNELS = 2
WINDOW_SECONDS = 60 * 60
SAMPLE_SECONDS = 60
EVALUATE_SECONDS = 10 * 60
MIN_ACTIVE_SECONDS = 45 * 60
MIN_EXPECTED = 3.0
LOW_RATIO = 0.25
GOOD_RATIO = 0.60
CONFIRM = 2
RESTART_GAP_SECONDS = 6 * 3600
SAVE_SECONDS = 5 * 60
BADGE_CHECK_SECONDS = 5 * 60


class WatchdogState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.samples = deque()
        self.credits = deque()
        self.last_sample = None
        self.last_evaluation = None
        self.low_count = 0
        self.good_count = 0
        self.alarm = False
        self.incident = 0
        self.restarted_at = None
        self.known_badges = None
        self.badge_checked = 0.0
        self.miner = None
        self.thread = None
        self.stop = threading.Event()
        self.last_verdict = None


STATE = WatchdogState()


# -- recording -------------------------------------------------------------------
def note_credit(reason, counter=1, now=None):
    if str(reason) != "WATCH" or counter <= 0:
        return
    now = time.time() if now is None else now
    with STATE.lock:
        for _ in range(int(counter)):
            STATE.credits.append(now)


def add_sample(now, channels):
    """One sample: how many live, watched, counted channels there are."""

    counted = min(max(int(channels), 0), MAX_COUNTED_CHANNELS)
    with STATE.lock:
        STATE.samples.append((now, counted))
        STATE.last_sample = now
        _trim(now)


def _trim(now):
    while STATE.samples and STATE.samples[0][0] < now - WINDOW_SECONDS - SAMPLE_SECONDS:
        STATE.samples.popleft()
    while STATE.credits and STATE.credits[0] < now - WINDOW_SECONDS:
        STATE.credits.popleft()


# -- judgement --------------------------------------------------------------------
def measure(now, window=WINDOW_SECONDS):
    """``(active seconds, channel minutes, credits)`` of the window."""

    start = now - window
    active = 0.0
    channel_minutes = 0.0
    with STATE.lock:
        samples = list(STATE.samples)
        credits = sum(1 for stamp in STATE.credits if start <= stamp <= now)
    previous = None
    for stamp, count in samples:
        if previous is not None and stamp > start:
            gap = min(stamp - max(previous, start), 2 * SAMPLE_SECONDS)
            if count > 0:
                active += gap
                channel_minutes += count * gap / 60.0
        previous = stamp
    return active, channel_minutes, credits


def verdict(now):
    """``("unknown"|"low"|"mid"|"good", expected, observed, active)``."""

    active, channel_minutes, credits = measure(now)
    expected = channel_minutes * RATE_PER_CHANNEL_HOUR / 60.0
    if active < MIN_ACTIVE_SECONDS or expected < MIN_EXPECTED:
        return "unknown", expected, credits, active
    if credits < LOW_RATIO * expected:
        return "low", expected, credits, active
    if credits >= GOOD_RATIO * expected:
        return "good", expected, credits, active
    return "mid", expected, credits, active


def evaluate(now):
    """One evaluation step.  Returns ``"alarm"``, ``"clear"`` or None."""

    state, expected, observed, active = verdict(now)
    STATE.last_verdict = {
        "status": state,
        "expected": round(expected, 1),
        "observed": observed,
        "active_minutes": int(active // 60),
    }
    if state == "unknown":
        if STATE.alarm and active == 0:
            # Nothing is watched any more: the incident is over without a verdict.
            STATE.alarm = False
            STATE.low_count = STATE.good_count = 0
        elif not STATE.alarm:
            STATE.low_count = 0
        return None
    if not STATE.alarm:
        STATE.low_count = STATE.low_count + 1 if state == "low" else 0
        if STATE.low_count >= CONFIRM:
            STATE.alarm = True
            STATE.incident = int(now)
            STATE.good_count = 0
            return "alarm"
        return None
    STATE.good_count = STATE.good_count + 1 if state == "good" else 0
    if STATE.good_count >= CONFIRM:
        STATE.alarm = False
        STATE.low_count = 0
        return "clear"
    return None


def restart_wanted(now):
    from TwitchChannelPointsMiner.eranio import dashboard

    if not dashboard.option("watchdog_restart", False):
        return False
    return STATE.restarted_at is None or now - STATE.restarted_at >= RESTART_GAP_SECONDS


def step(now=None):
    """One evaluation with its messages and the optional restart."""

    now = time.time() if now is None else now
    from TwitchChannelPointsMiner.eranio import dashboard

    if not dashboard.option("watchdog", True):
        return None
    result = evaluate(now)
    detail = STATE.last_verdict or {}
    if result == "alarm":
        text = (
            f"In der letzten Stunde kamen {detail.get('observed', 0)} Gutschriften fürs Zuschauen "
            f"an, erwartet waren etwa {detail.get('expected', 0)}. Der Miner schaut, "
            "bekommt aber kaum Punkte."
        )
        logger.warning("Punkte-Wächter: %s", text)
        notify.emit(
            "watchdog_alarm", text, dedupe="watchdog_alarm", key=f"watchdog_alarm|{STATE.incident}"
        )
        if restart_wanted(now):
            STATE.restarted_at = now
            notify.emit(
                "watchdog_alarm",
                "Der Miner wird neu gestartet.",
                title="Wächter startet neu",
                dedupe="watchdog_restart",
                key=f"watchdog_restart|{STATE.incident}",
            )
            _restart()
    elif result == "clear":
        text = "Die Gutschriften fürs Zuschauen kommen wieder an."
        logger.info("Punkte-Wächter: %s", text)
        notify.emit(
            "watchdog_clear", text, dedupe="watchdog_clear", key=f"watchdog_clear|{STATE.incident}"
        )
    return result


def _restart():
    miner = STATE.miner
    try:
        miner.twitch.restart_requested.set()
    except Exception:
        logger.warning("Punkte-Wächter: Neustart nicht möglich", exc_info=True)


# -- what the miner is doing --------------------------------------------------------
def counted_channels(streamers):
    """Channels that are live, watched and whose credits the miner books."""

    from TwitchChannelPointsMiner.classes.Settings import Settings
    from TwitchChannelPointsMiner.classes.entities.Streamer import is_drop_discovered
    from TwitchChannelPointsMiner.eranio import points

    total = 0
    for streamer in streamers:
        if getattr(streamer, "is_watching", False) is not True:
            continue
        if getattr(streamer, "is_online", False) is not True:
            continue
        if points.STATE.enabled.get(points._login(streamer)) is False:
            continue
        tracked = (
            not is_drop_discovered(streamer)
            or getattr(streamer, "explicitly_configured", False) is True
            or getattr(Settings, "track_category_streamer_points", False) is True
        )
        if tracked:
            total += 1
    return total


def sample_now(now=None):
    miner = STATE.miner
    if miner is None:
        return
    now = time.time() if now is None else now
    add_sample(now, counted_channels(list(miner.streamers)))


# -- badges ---------------------------------------------------------------------------
def check_badges(now=None):
    """New earned badge names since the last look (read from the miner's own
    list, no request).  The first look only remembers."""

    miner = STATE.miner
    twitch = getattr(miner, "twitch", None)
    names = getattr(twitch, "available_badge_names", None)
    if not isinstance(names, (set, frozenset, list, tuple)):
        return []
    current = {str(name) for name in names}
    if not current:
        # An empty answer (not loaded yet, failed request) says nothing: it
        # is neither remembered as the stock nor does it change it, so the
        # full list that follows is not mistaken for new badges.
        return []
    if STATE.known_badges is None:
        STATE.known_badges = current
        return []
    fresh = sorted(current - STATE.known_badges)
    STATE.known_badges |= current
    images = getattr(twitch, "available_badge_images", None)
    images = images if isinstance(images, dict) else {}
    titles = getattr(twitch, "available_badge_titles", None)
    titles = titles if isinstance(titles, dict) else {}
    for name in fresh:
        try:
            item = badge_news.find_item(name)
        except Exception:
            item = None
        image = notify.large_badge_image(
            images.get(name) or images.get(str(name).lower()) or (item or {}).get("image")
        )
        title = titles.get(name) or (item or {}).get("name") or name
        daily_summary.record_badge(title, now)
        notify.emit(
            "badge",
            notify.badge_text(title, item, now, markdown=bool(image)),
            dedupe=f"badge:{name}",
            key=f"badge|{name}",
            image=image,
        )
    return fresh


# -- hooks ----------------------------------------------------------------------------
def install():
    """Wraps ``Streamer.update_history`` (the one place where credits are
    booked).  The original always runs first and its result is kept."""

    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    original = Streamer.update_history
    if getattr(original, "_eranio_notify", False):
        return

    def update_history(self, reason_code, earned, counter=1, awarded_at=None):
        result = original(self, reason_code, earned, counter, awarded_at)
        try:
            note_credit(reason_code, counter)
            daily_summary.record_points(reason_code, earned, counter)
        except Exception:
            logger.debug("Gutschrift nicht notiert", exc_info=True)
        return result

    update_history._eranio_notify = True
    update_history._eranio_original = original
    Streamer.update_history = update_history


def note_drop_claim():
    daily_summary.record_drop()


# -- the loop ---------------------------------------------------------------------------
def tick(now=None):
    """One pass of the loop; every part is guarded on its own."""

    now = time.time() if now is None else now
    try:
        sample_now(now)
    except Exception:
        logger.debug("Wächter: Messung fehlgeschlagen", exc_info=True)
    if STATE.last_evaluation is None or now - STATE.last_evaluation >= EVALUATE_SECONDS:
        STATE.last_evaluation = now
        try:
            step(now)
        except Exception:
            logger.debug("Wächter: Auswertung fehlgeschlagen", exc_info=True)
    if now - STATE.badge_checked >= BADGE_CHECK_SECONDS:
        STATE.badge_checked = now
        try:
            check_badges(now)
        except Exception:
            logger.debug("Wächter: Abzeichen-Prüfung fehlgeschlagen", exc_info=True)
        try:
            badge_news.check()
        except Exception:
            logger.debug("Wächter: Abzeichen-Neuigkeiten fehlgeschlagen", exc_info=True)
    try:
        from TwitchChannelPointsMiner.eranio import transport_switch

        transport_switch.tick(now)
    except Exception:
        logger.debug("Wächter: Versandweg-Prüfung fehlgeschlagen", exc_info=True)
    try:
        from TwitchChannelPointsMiner.eranio import claims_route

        claims_route.tick(now)
    except Exception:
        logger.debug("Wächter: Bonus-Kisten-Prüfung fehlgeschlagen", exc_info=True)
    try:
        from TwitchChannelPointsMiner.eranio import alerts, db_backup

        alerts.check(now)
        db_backup.check(now)
    except Exception:
        logger.debug("Wächter: Warnungen oder Sicherung fehlgeschlagen", exc_info=True)
    try:
        notify.flush_drops()
        daily_summary.send_daily(now)
        daily_summary.send_weekly(now)
        if now - daily_summary.STATE.saved_at >= SAVE_SECONDS:
            daily_summary.save(now=now)
    except Exception:
        logger.debug("Wächter: Meldungen fehlgeschlagen", exc_info=True)


def start(miner):
    STATE.miner = miner
    notify.start(miner)
    daily_summary.load()
    if STATE.thread is not None and STATE.thread.is_alive():
        return
    STATE.stop = threading.Event()
    stop = STATE.stop

    def loop():
        while not stop.wait(SAMPLE_SECONDS):
            tick()

    STATE.thread = threading.Thread(target=loop, name="Punkte-Wächter", daemon=True)
    STATE.thread.start()


def finish():
    STATE.stop.set()
    try:
        daily_summary.save(force=True)
    except Exception:
        logger.debug("Tageszahlen nicht gespeichert", exc_info=True)

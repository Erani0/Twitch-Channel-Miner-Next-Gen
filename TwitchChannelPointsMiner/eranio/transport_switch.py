"""Automatic change of the way minute-watched events are sent (gql or spade).

Twitch may stop paying WATCH points for one way while it still accepts the
events (answer 204).  Then the other way usually still works.  The configured
way (``watch_event_transport``) is the *preferred* one; the *active* one can
differ and is changed while the miner runs, without a restart.

Rules:

- Signal: the base reports every "15 minutes of accepted minute-watched posts
  but no WATCH points" case of a channel through ``note_not_credited`` (a plain
  function call, no log reading).  Only events are counted here.
- Away from the preferred way: within 60 minutes at least 3 different channels
  report the case AND the credits of the same hour are below 25 % of the
  expectation (the measurement of the points watchdog).  One channel without
  channel points (for example a drop channel) never changes anything.
- Back to the preferred way: earliest 6 hours after the change, then a probe of
  30 minutes.  With at least 60 % of the expected credits it stays; otherwise
  it goes back at once and the next try comes after 12 hours, then 24 hours
  (doubling, at most 24 hours).
- Between two changes at least 30 minutes pass.
- A fallback way that does not pay either is not left again: then it is not
  the way that is wrong.

Nothing runs in the minute watcher except two cheap reads (``effective``) and
one append (``note_not_credited``).  Decisions are made once a minute in the
thread of the points watchdog (``tick``); the state is kept in a file, so a
restart keeps it.
"""

import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60 * 60
MIN_CHANNELS = 2
LOW_RATIO = 0.25
GOOD_RATIO = 0.60
MIN_EXPECTED = 2.0
PROBE_MIN_EXPECTED = 1.5
MIN_GAP_SECONDS = 30 * 60
PROBE_SECONDS = 30 * 60
PROBE_MAX_SECONDS = 3 * 3600
RETRY_SECONDS = (6 * 3600, 12 * 3600, 24 * 3600)
VALID = ("gql", "spade")
MAX_EVENTS = 500
BERLIN = ZoneInfo("Europe/Berlin")


class SwitchState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.path = None
        self.preferred = None
        self.active = None
        self.events = deque(maxlen=MAX_EVENTS)
        self.changed_at = 0.0
        self.away_since = None
        self.next_retry_at = None
        self.backoff_step = 0
        self.probe_started = None
        self.enabled = True
        self.warned_both = 0.0


STATE = SwitchState()


def other(transport):
    return "gql" if transport == "spade" else "spade"


def _now():
    return time.time()


def _time_text(stamp):
    if not stamp:
        return None
    return datetime.fromtimestamp(stamp, BERLIN).strftime("%d.%m.%Y %H:%M")


# -- state file ------------------------------------------------------------------
def configure(path=None):
    with STATE.lock:
        STATE.path = path
    _load()


def _load():
    path = STATE.path
    if not path:
        return
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(data, dict):
        return
    with STATE.lock:
        preferred = data.get("preferred")
        active = data.get("active")
        STATE.preferred = preferred if preferred in VALID else None
        STATE.active = active if active in VALID and active != STATE.preferred else None
        STATE.changed_at = _number(data.get("changed_at")) or 0.0
        STATE.away_since = _number(data.get("away_since"))
        STATE.next_retry_at = _number(data.get("next_retry_at"))
        STATE.probe_started = _number(data.get("probe_started"))
        step = data.get("backoff_step")
        STATE.backoff_step = step if isinstance(step, int) and not isinstance(step, bool) and step >= 0 else 0
        if STATE.active is not None and STATE.next_retry_at is None:
            # A saved fallback without a retry time would never try the
            # preferred way again: schedule the first retry from the change.
            STATE.next_retry_at = (STATE.changed_at or time.time()) + RETRY_SECONDS[0]


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _save():
    path = STATE.path
    if not path:
        return
    with STATE.lock:
        data = {
            "preferred": STATE.preferred,
            "active": STATE.active,
            "changed_at": STATE.changed_at,
            "away_since": STATE.away_since,
            "next_retry_at": STATE.next_retry_at,
            "backoff_step": STATE.backoff_step,
            "probe_started": STATE.probe_started,
        }
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        temporary = f"{path}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temporary, path)
    except OSError:
        logger.debug("Versandweg: Zustand nicht gespeichert", exc_info=True)


# -- what the minute watcher calls ------------------------------------------------
def effective(configured):
    """The way to send the next event: the active one, else the configured."""

    with STATE.lock:
        if STATE.preferred != configured:
            # The configured way changed (new start with another setting): the
            # old state is of no use any more.
            changed = STATE.preferred is not None
            STATE.preferred = configured
            if changed:
                STATE.active = None
                STATE.away_since = STATE.next_retry_at = STATE.probe_started = None
                STATE.backoff_step = 0
        return STATE.active or configured


def note_not_credited(channel, transport):
    """One "accepted but not credited" case of a channel (no network)."""

    with STATE.lock:
        current = STATE.active or STATE.preferred
        if current is not None and transport != current:
            return
        STATE.events.append((_now(), str(channel), transport))


# -- judgement -------------------------------------------------------------------------
def _expectation(start, now):
    """``(expected credits, credits)`` between ``start`` and ``now``."""

    from TwitchChannelPointsMiner.eranio import watchdog

    _, channel_minutes, credits = watchdog.measure(now, window=max(now - start, 1.0))
    return channel_minutes * watchdog.RATE_PER_CHANNEL_HOUR / 60.0, credits


def failing_channels(now):
    with STATE.lock:
        current = STATE.active or STATE.preferred
        return {
            channel
            for stamp, channel, transport in STATE.events
            if now - stamp <= WINDOW_SECONDS and transport == current
        }


def should_leave(now):
    """Reason text when the active way should be left, else None."""

    channels = failing_channels(now)
    if len(channels) < MIN_CHANNELS:
        return None
    expected, credits = _expectation(now - WINDOW_SECONDS, now)
    if expected < MIN_EXPECTED or credits >= LOW_RATIO * expected:
        return None
    return (
        f"{len(channels)} Kanäle ohne Gutschrift nach 15 Minuten, "
        f"{credits} statt etwa {expected:.0f} Gutschriften in der letzten Stunde"
    )


# -- the changes ---------------------------------------------------------------------------
def _announce_leave(old, new, reason, now):
    from TwitchChannelPointsMiner.eranio import notify

    text = f"Versandweg gewechselt: {old} -> {new} (Grund: {reason})"
    logger.warning("%s", text)
    notify.emit(
        "transport_switch",
        f"{text}. Der Miner meldet die Zuschauzeit ab jetzt über {new}, ohne Neustart.",
        key=f"transport_switch|{int(now)}",
    )


def _announce_back(preferred, now):
    from TwitchChannelPointsMiner.eranio import notify

    text = f"Versandweg zurück auf {preferred}"
    logger.info("%s", text)
    notify.emit(
        "transport_back",
        f"{text}. Der Probebetrieb war erfolgreich, die Gutschriften kommen wieder an.",
        key=f"transport_back|{int(now)}",
    )


def _retry_delay(step):
    return RETRY_SECONDS[min(step, len(RETRY_SECONDS) - 1)]


def _go_away(now, reason, first):
    with STATE.lock:
        old = STATE.active or STATE.preferred
        new = other(old)
        STATE.active = new
        STATE.changed_at = now
        STATE.probe_started = None
        STATE.events.clear()
        if first:
            STATE.away_since = now
            STATE.backoff_step = 0
        else:
            STATE.backoff_step += 1
        STATE.next_retry_at = now + _retry_delay(STATE.backoff_step)
    _save()
    _announce_leave(old, new, reason, now)
    if new == "spade":
        _prefetch_spade()


def _start_probe(now):
    with STATE.lock:
        preferred = STATE.preferred
        STATE.active = None
        STATE.changed_at = now
        STATE.probe_started = now
        STATE.events.clear()
    _save()
    logger.info("Versandweg: Probebetrieb mit %s für 30 Minuten", preferred)


def _end_probe(now):
    started = STATE.probe_started
    waited = now - started
    if waited < PROBE_SECONDS:
        return
    expected, credits = _expectation(started, now)
    if expected < PROBE_MIN_EXPECTED:
        if waited < PROBE_MAX_SECONDS:
            return
        verdict_good = True
    else:
        verdict_good = credits >= GOOD_RATIO * expected
    if verdict_good:
        with STATE.lock:
            preferred = STATE.preferred
            STATE.probe_started = None
            STATE.away_since = STATE.next_retry_at = None
            STATE.backoff_step = 0
            STATE.changed_at = now
        _save()
        _announce_back(preferred, now)
        return
    reason = f"Probebetrieb mit {STATE.preferred}: {credits} statt etwa {expected:.0f} Gutschriften"
    _go_away(now, reason, first=False)


def _reset_to_preferred(now):
    with STATE.lock:
        STATE.active = None
        STATE.away_since = STATE.next_retry_at = STATE.probe_started = None
        STATE.backoff_step = 0
        STATE.changed_at = now
        STATE.events.clear()
    _save()
    logger.info("Versandweg: automatischer Wechsel aus, es gilt wieder der gewählte Weg")


def tick(now=None):
    """One decision step (once a minute, thread of the points watchdog)."""

    from TwitchChannelPointsMiner.eranio import dashboard

    now = _now() if now is None else now
    enabled = dashboard.option("transport_auto", True)
    with STATE.lock:
        STATE.enabled = enabled
        known = STATE.preferred is not None
        away = STATE.active is not None
        probing = STATE.probe_started is not None
    if not known:
        return None
    if not enabled:
        if away or probing:
            _reset_to_preferred(now)
        return None
    if probing:
        _end_probe(now)
        return "probe"
    if away:
        if STATE.next_retry_at is not None and now >= STATE.next_retry_at and now - STATE.changed_at >= MIN_GAP_SECONDS:
            _start_probe(now)
            return "probe-start"
        return None
    if now - STATE.changed_at < MIN_GAP_SECONDS:
        return None
    reason = should_leave(now)
    if reason is None:
        return None
    _go_away(now, reason, first=True)
    return "away"


def _prefetch_spade():
    """Loads the spade URLs of the watched channels on its own thread, so the
    first events of the new way are not skipped (the minute watcher never
    waits for it)."""

    from TwitchChannelPointsMiner.eranio import watchdog

    miner = watchdog.STATE.miner
    twitch = getattr(miner, "twitch", None)
    if twitch is None or not hasattr(twitch, "get_spade_url"):
        return

    def work():
        for streamer in list(getattr(miner, "streamers", [])):
            stream = getattr(streamer, "stream", None)
            if getattr(streamer, "is_watching", False) is True and getattr(stream, "spade_url", 1) is None:
                try:
                    twitch.get_spade_url(streamer)
                except Exception:
                    logger.debug("Versandweg: Spade-Adresse nicht geladen", exc_info=True)

    threading.Thread(target=work, name="Versandweg-Vorbereitung", daemon=True).start()


def status():
    """For the settings page (owner only): preferred and active way."""

    with STATE.lock:
        preferred = STATE.preferred
        active = STATE.active or preferred
        return {
            "preferred": preferred,
            "active": active,
            "switched": bool(preferred and active != preferred),
            "probing": STATE.probe_started is not None,
            "next_retry": _time_text(STATE.next_retry_at),
            "since": _time_text(STATE.away_since),
            "enabled": STATE.enabled,
        }

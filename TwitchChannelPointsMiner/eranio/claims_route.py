"""The way bonus boxes are found: PubSub (old) or an own query (new).

Twitch announces a bonus box on the PubSub topic ``community-points-user-v1``.
The base can read the points context of the watched channels instead
(``Twitch._poll_bonus_claims_without_push``, run by the minute watcher whenever
``claims_push_available`` says no).  This file decides which way is used; the
setting ``claims_route`` has three values:

- ``auto`` (default): PubSub as long as it delivers; the own query when the
  connection is missing for 3 minutes or Twitch refuses the topic, or when
  PubSub is connected but silent (see below).
- ``push``: only PubSub, never an own query.
- ``poll``: only the own query.

Silent PubSub: once per 30 minutes at most one watched, online channel with
channel points is asked for a waiting box.  A box PubSub never announced is
taken up again after 4 minutes; if it is still waiting it is claimed and counts
as a miss.  Two misses within two hours switch to the own query.  A box that
PubSub announces resets the misses.  A single miss never switches.

Back to PubSub: earliest 2 hours after a switch, with a healthy connection and
at least 2 boxes PubSub announced since the switch (it keeps announcing while
the own query runs).  Two changes are at least 30 minutes apart.  The state is
kept in a file, so a restart keeps it.

A box is never claimed twice: ``begin_claim`` is asked by every claim path.
"""

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MODES = ("auto", "push", "poll")
DEFAULT_MODE = "auto"
DOWN_SECONDS = 3 * 60
SAMPLE_SECONDS = 30 * 60
CONFIRM_SECONDS = 4 * 60
MISSES_NEEDED = 2
MISS_WINDOW_SECONDS = 2 * 3600
MIN_STAY_SECONDS = 2 * 3600
MIN_GAP_SECONDS = 30 * 60
PUSH_PROOFS = 2
KEEP_IDS = 500
BERLIN = ZoneInfo("Europe/Berlin")


class RouteState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.path = None
        self.route = "push"
        self.changed_at = 0.0
        self.reason = None
        self.misses = []
        self.pending = None
        self.last_sample = 0.0
        self.sampled = {}
        self.proofs = []
        self.push_ok = True
        self.down_since = None
        self.healthy_since = None
        self.seen_push = OrderedDict()
        self.claimed = OrderedDict()
        self.busy = False
        self.mode = DEFAULT_MODE


STATE = RouteState()


def _now():
    return time.time()


def _time_text(stamp):
    if not stamp:
        return None
    return datetime.fromtimestamp(stamp, BERLIN).strftime("%d.%m.%Y %H:%M")


def mode():
    from TwitchChannelPointsMiner.eranio import dashboard

    return dashboard.choice_option("claims_route", DEFAULT_MODE, MODES)


# -- state file ------------------------------------------------------------------
def configure(path=None):
    with STATE.lock:
        STATE.path = path
    _load()


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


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
        STATE.route = data.get("route") if data.get("route") in ("push", "poll") else "push"
        STATE.changed_at = _number(data.get("changed_at")) or 0.0
        reason = data.get("reason")
        STATE.reason = reason if isinstance(reason, str) else None
        STATE.last_sample = _number(data.get("last_sample")) or 0.0
        STATE.misses = [v for v in (_number(x) for x in data.get("misses") or []) if v is not None]
        STATE.proofs = [str(x) for x in (data.get("proofs") or []) if isinstance(x, (str, int))]


def _save():
    path = STATE.path
    if not path:
        return
    with STATE.lock:
        data = {
            "route": STATE.route,
            "changed_at": STATE.changed_at,
            "reason": STATE.reason,
            "last_sample": STATE.last_sample,
            "misses": list(STATE.misses),
            "proofs": list(STATE.proofs),
        }
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        temporary = f"{path}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temporary, path)
    except OSError:
        logger.debug("Bonus-Kisten: Zustand nicht gespeichert", exc_info=True)


# -- what the base calls -----------------------------------------------------------
def _remember(table, key, now):
    table[key] = now
    table.move_to_end(key)
    while len(table) > KEEP_IDS:
        table.popitem(last=False)


def begin_claim(claim_id):
    """False when this box was claimed already (or is being claimed)."""

    if claim_id in (None, ""):
        return True
    with STATE.lock:
        if claim_id in STATE.claimed:
            return False
        _remember(STATE.claimed, claim_id, _now())
        return True


def forget_claim(claim_id):
    """A claim that failed may be tried again."""

    with STATE.lock:
        STATE.claimed.pop(claim_id, None)


def note_push(claim_id):
    """PubSub announced a box (called before the claim, no network)."""

    changed = False
    with STATE.lock:
        if claim_id in (None, ""):
            return
        _remember(STATE.seen_push, claim_id, _now())
        if STATE.misses:
            STATE.misses = []
            changed = True
        if STATE.route == "poll" and str(claim_id) not in STATE.proofs:
            STATE.proofs.append(str(claim_id))
            del STATE.proofs[:-20]
            changed = True
    if changed:
        _save()


def available(push_ok, now=None):
    """The ``claims_push_available`` answer the minute watcher gets.

    ``push_ok`` is the base's own answer (connection open, topic accepted)."""

    now = _now() if now is None else now
    chosen = mode()
    switch = None
    with STATE.lock:
        STATE.mode = chosen
        STATE.push_ok = push_ok
        if push_ok:
            STATE.down_since = None
            if STATE.healthy_since is None:
                STATE.healthy_since = now
        else:
            STATE.healthy_since = None
            if STATE.down_since is None:
                STATE.down_since = now
        if chosen == "push":
            return True
        if chosen == "poll":
            return False
        if STATE.route == "poll":
            return False
        if (
            STATE.down_since is not None
            and now - STATE.down_since >= DOWN_SECONDS
            and now - STATE.changed_at >= MIN_GAP_SECONDS
        ):
            switch = "PubSub meldet seit 3 Minuten keine Kisten (Verbindung fehlt oder Twitch lehnt das Thema ab)"
    if switch is not None:
        _go_poll(now, switch)
        return False
    return push_ok


# -- changes -------------------------------------------------------------------------------
def _go_poll(now, reason):
    from TwitchChannelPointsMiner.eranio import notify

    with STATE.lock:
        if STATE.route == "poll":
            return
        STATE.route = "poll"
        STATE.changed_at = now
        STATE.reason = reason
        STATE.misses = []
        STATE.pending = None
        STATE.proofs = []
    _save()
    text = f"Bonus-Kisten: Wechsel auf die eigene Abfrage (Grund: {reason})"
    logger.warning("%s", text)
    notify.emit(
        "claims_route_poll",
        f"{text}. Der Miner fragt die geschauten Kanäle jede Minute selbst, ohne Neustart.",
        key=f"claims_route_poll|{int(now)}",
    )


def _go_push(now):
    from TwitchChannelPointsMiner.eranio import notify

    with STATE.lock:
        if STATE.route == "push":
            return
        STATE.route = "push"
        STATE.changed_at = now
        STATE.reason = None
        STATE.misses = []
        STATE.pending = None
        STATE.proofs = []
    _save()
    text = "Bonus-Kisten: zurück auf PubSub"
    logger.info("%s", text)
    notify.emit(
        "claims_route_push",
        f"{text}. Es hat in den letzten Stunden wieder Kisten gemeldet.",
        key=f"claims_route_push|{int(now)}",
    )


def _miss(now, channel):
    with STATE.lock:
        STATE.misses = [stamp for stamp in STATE.misses if now - stamp <= MISS_WINDOW_SECONDS] + [now]
        enough = len(STATE.misses) >= MISSES_NEEDED
        gap_ok = now - STATE.changed_at >= MIN_GAP_SECONDS
    _save()
    logger.info("Bonus-Kisten: eine Kiste bei %s lag bereit, PubSub hatte sie nicht gemeldet", channel)
    if enough and gap_ok:
        _go_poll(now, "PubSub ist verbunden, meldet aber keine Kisten mehr")


# -- the quiet check ---------------------------------------------------------------------------
def _twitch():
    from TwitchChannelPointsMiner.eranio import watchdog

    miner = watchdog.STATE.miner
    return miner, getattr(miner, "twitch", None)


def _candidates(miner):
    from TwitchChannelPointsMiner.eranio import points

    found = []
    for streamer in list(getattr(miner, "streamers", [])):
        if getattr(streamer, "is_watching", False) is not True:
            continue
        if getattr(streamer, "is_online", False) is not True:
            continue
        if getattr(streamer, "channel_id", None) is None:
            continue
        try:
            if not points.has_points(streamer):
                continue
        except Exception:
            continue
        found.append(streamer)
    return found


def _read_claim(twitch, streamer, stopping):
    from TwitchChannelPointsMiner.classes.gql.Integration import BONUS_POLL_ATTEMPT_STRATEGY

    def read():
        return twitch.gql.get_channel_points_context(
            streamer.username,
            attempt_strategy=BONUS_POLL_ATTEMPT_STRATEGY,
            should_stop=stopping,
        )

    semaphore = getattr(twitch, "channel_points_semaphore", None)
    if semaphore is None:
        response = read()
    else:
        with semaphore:
            response = read()
    channel = response.community.channel if response and response.community else None
    community_points = channel.edge.community_points if channel is not None and channel.edge is not None else None
    return getattr(community_points, "available_claim", None)


def _sample(now):
    miner, twitch = _twitch()
    if twitch is None:
        return
    stopping = lambda: getattr(twitch, "running", True) is not True  # noqa: E731
    candidates = _candidates(miner)
    with STATE.lock:
        STATE.last_sample = now
        order = sorted(candidates, key=lambda s: STATE.sampled.get(s.username, 0.0))
    _save()
    if not order or stopping():
        return
    streamer = order[0]
    with STATE.lock:
        STATE.sampled[streamer.username] = now
    try:
        claim = _read_claim(twitch, streamer, stopping)
    except Exception:
        logger.debug("Bonus-Kisten: Stichprobe fehlgeschlagen", exc_info=True)
        return
    claim_id = getattr(claim, "id", None)
    if claim_id is None:
        return
    with STATE.lock:
        if claim_id in STATE.seen_push or claim_id in STATE.claimed:
            return
        STATE.pending = {"id": claim_id, "channel_id": streamer.channel_id, "name": streamer.username, "at": now}


def _confirm(now):
    with STATE.lock:
        pending = STATE.pending
        if pending is None or now - pending["at"] < CONFIRM_SECONDS:
            return
        STATE.pending = None
        if pending["id"] in STATE.seen_push:
            return
    if not begin_claim(pending["id"]):
        return
    miner, twitch = _twitch()
    if twitch is None or getattr(twitch, "running", True) is not True:
        forget_claim(pending["id"])
        return
    from TwitchChannelPointsMiner.classes.gql.Integration import BONUS_POLL_ATTEMPT_STRATEGY

    try:
        twitch.gql.claim_community_points(
            pending["channel_id"],
            pending["id"],
            attempt_strategy=BONUS_POLL_ATTEMPT_STRATEGY,
            should_stop=lambda: getattr(twitch, "running", True) is not True,
        )
    except Exception:
        forget_claim(pending["id"])
        logger.debug("Bonus-Kisten: Kiste nicht mehr abholbar", exc_info=True)
        return
    _miss(now, pending["name"])


def _work(now):
    try:
        _confirm(now)
        with STATE.lock:
            due = now - STATE.last_sample >= SAMPLE_SECONDS and STATE.push_ok and STATE.pending is None
        if due:
            _sample(now)
    except Exception:
        logger.debug("Bonus-Kisten: Prüfung fehlgeschlagen", exc_info=True)
    finally:
        with STATE.lock:
            STATE.busy = False


def tick(now=None):
    """One decision step (once a minute, thread of the points watchdog)."""

    now = _now() if now is None else now
    chosen = mode()
    with STATE.lock:
        STATE.mode = chosen
        if chosen != "auto":
            STATE.pending = None
            return None
        route = STATE.route
        if route == "poll":
            stay = now - STATE.changed_at >= MIN_STAY_SECONDS
            proven = len(STATE.proofs) >= PUSH_PROOFS
            healthy = STATE.push_ok and STATE.healthy_since is not None
        else:
            sample_due = now - STATE.last_sample >= SAMPLE_SECONDS and STATE.push_ok
            confirm_due = STATE.pending is not None and now - STATE.pending["at"] >= CONFIRM_SECONDS
            if STATE.busy or not (sample_due and STATE.pending is None or confirm_due):
                return None
            STATE.busy = True
    if route == "poll":
        if stay and proven and healthy:
            _go_push(now)
            return "push"
        return None
    threading.Thread(target=_work, args=(now,), name="Bonus-Kisten-Pruefung", daemon=True).start()
    return "check"


def status():
    """For the settings page (owner only)."""

    with STATE.lock:
        chosen = STATE.mode
        active = STATE.route if chosen == "auto" else ("push" if chosen == "push" else "poll")
        return {
            "mode": chosen,
            "active": active,
            "switched": chosen == "auto" and STATE.route == "poll",
            "since": _time_text(STATE.changed_at) if STATE.route == "poll" else None,
            "reason": STATE.reason,
        }

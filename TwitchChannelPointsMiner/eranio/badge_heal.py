"""Self healing for a running free channel badge.

Twitch counts badge minutes for one stream of the account. While a channel
badge is watched, its minutes are read about every three minutes
(``DropChannelCampaignsProgress`` for that channel only). When the watching is
assumed to run but no minute is added for ``STALL_SECONDS``:

1. the channel is opened again,
2. after ``SINGLE_AFTER_SECONDS`` more without a minute only this channel is
   watched. This stays until minutes come again and for at least
   ``SINGLE_MIN_SECONDS`` after that. Then open streaks may take both places
   for at most ``PAUSE_SECONDS`` (without the badge channel), then the badge
   channel is alone again,
3. after ``RETRY_NORMAL_SECONDS`` the normal way is tried again. When even
   the single stage brings no minute within ``GIVE_UP_SECONDS`` the campaign
   waits ``DEFER_SECONDS`` and is reported once.

Nothing is decided on a missing or failed read.
"""

import copy
import logging
import threading

logger = logging.getLogger(__name__)

POLL_SECONDS = 180
FRESH_VALID_SECONDS = 6 * 60
STALL_SECONDS = 12 * 60
SINGLE_AFTER_SECONDS = 8 * 60
SINGLE_MIN_SECONDS = 40 * 60
PAUSE_SECONDS = 15 * 60
RETRY_NORMAL_SECONDS = 3 * 3600
GIVE_UP_SECONDS = 20 * 60
DEFER_SECONDS = 2 * 3600
NEAR_DONE_MINUTES = 15
BACKOFF_START_SECONDS = 30 * 60
BACKOFF_MAX_SECONDS = 4 * 3600
RETIRE_SECONDS = 6 * 3600

SINGLE = "single"
PAUSE = "pause"


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.fresh = {}
        self.fresh_ok_at = {}
        self.news = False
        self.last_poll = None
        self.failures = 0
        self.backoff_until = 0
        self.running = False
        self.now = 0.0
        self.deferred = {}
        self.cid = None
        self.minutes = None
        self.gain_at = 0.0
        self.last_tick = 0.0
        self.stage = 0
        self.stage1_at = 0.0
        self.stage2_at = 0.0
        self.resume_at = None
        self.phase = None
        self.phase_at = 0.0


STATE = State()


def reset():
    with STATE.lock:
        STATE.reset()


def take_news():
    """True once after a read brought other minutes than the one before."""
    with STATE.lock:
        news, STATE.news = STATE.news, False
        return news


def mode():
    return STATE.phase


def deferred(cid):
    until = STATE.deferred.get(str(cid))
    return until is not None and STATE.now < until


def status_text(cid):
    if STATE.cid == cid and STATE.phase == SINGLE:
        return "läuft, schaut nur diesen Kanal, bis wieder Minuten zählen"
    if STATE.cid == cid and STATE.phase == PAUSE:
        return "läuft, kurze Serienpause, danach wieder nur dieser Kanal"
    until = STATE.deferred.get(str(cid))
    if until is not None and STATE.now < until:
        return (
            "zurückgestellt, Twitch zählt hier keine Minuten, nächster Versuch später"
        )
    return None


def fresh_valid(cid, now):
    ok = STATE.fresh_ok_at.get(cid)
    return ok is not None and now - ok <= FRESH_VALID_SECONDS


def apply_fresh(view):
    """The higher of inventory and fresh minutes counts."""
    minutes = STATE.fresh.get(view.id)
    if not minutes:
        return
    for drop in view.drops:
        value = minutes.get(str(getattr(drop, "id", "")))
        if value is None or getattr(drop, "is_claimed", False):
            continue
        required = getattr(drop, "minutes_required", 0) or 0
        if required and value > drop.current_minutes_watched:
            drop.current_minutes_watched = min(value, required)


def current_minutes(view):
    values = [
        d.current_minutes_watched
        for d in view.drops
        if not d.is_claimed and d.minutes_required > 0
    ]
    return min(values) if values else None


def _log(text, *args):
    logger.info("Kanal-Abzeichen: " + text, *args)


def _clear(now):
    STATE.cid = None
    STATE.minutes = None
    STATE.stage = 0
    STATE.resume_at = None
    STATE.phase = None
    STATE.last_tick = now


def tick(view, login, watching, now, streaks_open=False, urgent=False, reopen=None):
    """One step per published round. ``view`` is the picked campaign or None."""
    with STATE.lock:
        STATE.now = now
        STATE.deferred = {c: u for c, u in STATE.deferred.items() if u > now}
        paused = (
            view is not None and STATE.phase == PAUSE and STATE.cid == view.id
        )
        eligible = (
            view is not None
            and (watching or paused)
            and getattr(view, "badge_stage", 0) in (1, 2)
            and view.free_channel_badge()
            and not deferred(view.id)
        )
        if not eligible:
            _clear(now)
            return
        minutes = current_minutes(view)
        if STATE.cid != view.id or minutes is None:
            STATE.cid = view.id
            STATE.minutes = minutes
            STATE.gain_at = now
            STATE.stage = 0
            STATE.resume_at = None
            STATE.phase = None
            STATE.last_tick = now
            return
        elapsed = max(0.0, now - STATE.last_tick)
        STATE.last_tick = now
        if STATE.phase == PAUSE:
            STATE.gain_at += elapsed
            if now - STATE.phase_at >= PAUSE_SECONDS or not streaks_open:
                STATE.phase = SINGLE
                STATE.phase_at = now
                STATE.resume_at = now
                _log("Serienpause vorbei, %s wird wieder allein geschaut", login)
            return
        if minutes > STATE.minutes:
            STATE.minutes = minutes
            STATE.gain_at = now
            if STATE.stage == 1:
                STATE.stage = 0
                _log("Minuten zählen bei %s wieder", login)
            if STATE.stage == 2 and STATE.resume_at is None:
                STATE.resume_at = now
                _log("Minuten zählen bei %s wieder, bleibt noch allein", login)
            if STATE.stage != 2:
                return
        if not fresh_valid(view.id, now):
            STATE.gain_at += elapsed
            return
        if STATE.stage == 0:
            if now - STATE.gain_at >= STALL_SECONDS:
                STATE.stage = 1
                STATE.stage1_at = now
                _log(
                    "bei %s seit %d Minuten keine neue Minute, Kanal wird neu geöffnet",
                    login,
                    (now - STATE.gain_at) // 60,
                )
                if reopen is not None:
                    reopen(login)
            return
        if STATE.stage == 1:
            if now - max(STATE.gain_at, STATE.stage1_at) >= SINGLE_AFTER_SECONDS:
                STATE.stage = 2
                STATE.stage2_at = now
                STATE.resume_at = None
                STATE.phase = SINGLE
                STATE.phase_at = now
                _log(
                    "bei %s zählen weiter keine Minuten, es wird nur noch dieser Kanal geschaut",
                    login,
                )
            return
        if now - STATE.stage2_at >= RETRY_NORMAL_SECONDS:
            _log("%s: der normale Weg wird erneut versucht", login)
            STATE.stage = 0
            STATE.phase = None
            STATE.gain_at = now
            STATE.resume_at = None
            return
        if STATE.resume_at is None:
            if now - STATE.stage2_at >= GIVE_UP_SECONDS:
                STATE.deferred[view.id] = now + DEFER_SECONDS
                text = (
                    f"{getattr(view, 'display_name', view.name)}: Twitch zählt auch bei "
                    "einem einzigen Kanal keine Minuten, die Kampagne wird 2 Stunden zurückgestellt"
                )
                _log("%s", text)
                try:
                    from TwitchChannelPointsMiner.eranio import selfcheck

                    selfcheck.warn(text, now, key=f"heal:{view.id}")
                except Exception:
                    logger.debug("Meldung nicht möglich", exc_info=True)
                _clear(now)
            return
        remaining = view.remaining_minutes()
        near_done = remaining is not None and remaining <= NEAR_DONE_MINUTES
        waited = now - STATE.resume_at >= SINGLE_MIN_SECONDS
        if streaks_open and not near_done and (waited or urgent):
            STATE.phase = PAUSE
            STATE.phase_at = now
            _log("%s: kurze Serienpause für offene Serien", login)


def due_poll(now):
    with STATE.lock:
        if STATE.running or now < STATE.backoff_until:
            return False
        return STATE.last_poll is None or now - STATE.last_poll >= POLL_SECONDS


def _fail(now, reason, retire=False):
    with STATE.lock:
        STATE.failures += 1
        wait = (
            RETIRE_SECONDS
            if retire
            else min(
                BACKOFF_START_SECONDS * 2 ** (STATE.failures - 1), BACKOFF_MAX_SECONDS
            )
        )
        STATE.backoff_until = now + wait
        first = STATE.failures == 1
    (logger.info if first else logger.debug)(
        "Kanal-Abzeichen: Minutenabfrage pausiert (%s)", reason
    )


def read_minutes(response, cid):
    """{group id: minutes} of the campaign in the answer, None when unusable."""
    data = response.get("data") if isinstance(response, dict) else None
    listed = (
        data.get("channelDropCampaignsProgress") if isinstance(data, dict) else None
    )
    if not isinstance(listed, list):
        return None
    for campaign in listed:
        if not isinstance(campaign, dict) or str(campaign.get("id")) != cid:
            continue
        result = {}
        for group in campaign.get("rewardGroups") or []:
            if not isinstance(group, dict):
                continue
            criteria = group.get("progressCriteria") or {}
            own = group.get("self") or {}
            value = own.get("currentMinutesWatched")
            if criteria.get("requirementType") == "WATCH" and group.get("id"):
                if isinstance(value, int) and not isinstance(value, bool):
                    result[str(group["id"])] = max(value, 0)
                elif value is None:
                    result[str(group["id"])] = 0
        return result
    return None


def poll(gql, cid, channel_id, now):
    from TwitchChannelPointsMiner.eranio import channel_badges
    from TwitchChannelPointsMiner.utils.AttemptStrategy import AttemptStrategy

    operation = copy.deepcopy(channel_badges.REQUEST)
    operation["variables"] = {"channelID": str(channel_id)}
    try:
        responses = gql.post_gql_request_batch_raw(
            channel_badges.OPERATION, [operation], AttemptStrategy(attempts=1)
        )
    except Exception as error:
        _fail(now, type(error).__name__)
        return
    if not isinstance(responses, list) or len(responses) != 1:
        _fail(now, "unerwartete Antwort")
        return
    response = responses[0]
    if isinstance(response, dict) and channel_badges._unknown_query(response):
        _fail(now, "Abfrage unbekannt", retire=True)
        return
    minutes = read_minutes(response, cid)
    if minutes is None:
        _fail(now, "fremde Antwort")
        return
    with STATE.lock:
        STATE.failures = 0
        STATE.backoff_until = 0
        STATE.news = STATE.news or STATE.fresh.get(cid) != minutes
        STATE.fresh[cid] = minutes
        STATE.fresh_ok_at[cid] = now


def maybe_poll(twitch, cid, channel_id, now):
    """Start the read on the shared pool. Returns whether it was queued."""
    from TwitchChannelPointsMiner.eranio import online_check

    if getattr(twitch, "gql", None) is None or not channel_id:
        return False
    if not due_poll(now):
        return False
    with STATE.lock:
        if STATE.running:
            return False
        STATE.running = True
        STATE.last_poll = now

    def job():
        try:
            poll(twitch.gql, cid, channel_id, now)
        finally:
            with STATE.lock:
                STATE.running = False

    queued = online_check.submit_job("badge-minutes", job, 30)
    if not queued:
        with STATE.lock:
            STATE.running = False
            STATE.last_poll = None
    return queued

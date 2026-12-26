"""A running free channel badge is watched alone, streaks get fixed breaks.

Twitch counts badge minutes for one stream of the account. With a second
channel beside it the minutes come only now and then, whatever is opened last
(measured 2026-12-25), alone they come one per minute. So:

1. the badge channel is watched alone for ``SINGLE_MIN_SECONDS``,
2. then open streaks take both places for at most ``PAUSE_SECONDS``. When the
   break starts is decided by ``streak.pause_situation`` (a high streak at
   once, a medium one after 15 minutes of live time, small ones later and
   together). Without that decision the old rule stays: after
   ``SINGLE_MIN_SECONDS``, a streak that would expire after
   ``URGENT_MIN_SECONDS``. There is no break when the badge needs at most
   ``NEAR_DONE_MINUTES`` more,
3. the minutes are read about every three minutes
   (``DropChannelCampaignsProgress`` for that channel only). Without a new one
   for ``STALL_SECONDS`` the channel is opened again, after ``GIVE_UP_SECONDS``
   the campaign waits ``DEFER_SECONDS`` and is reported once.

Nothing is decided on a missing or failed read.
"""

import copy
import logging
import threading

from TwitchChannelPointsMiner.eranio import quests

logger = logging.getLogger(__name__)

POLL_SECONDS = 180
FRESH_VALID_SECONDS = 6 * 60
STALL_SECONDS = 12 * 60
SINGLE_MIN_SECONDS = 40 * 60
PAUSE_SECONDS = 15 * 60
URGENT_MIN_SECONDS = 20 * 60
GIVE_UP_SECONDS = 25 * 60
DEFER_SECONDS = 2 * 3600
NEAR_DONE_MINUTES = 15
MIN_ALONE_SECONDS = 10 * 60
HIGH_MIN_ALONE_SECONDS = 2 * 60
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
        self.reopened = False
        self.resume_at = 0.0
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
        return "läuft, wird allein geschaut, damit jede Minute zählt"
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
        if f"{view.id}#{getattr(drop, 'id', '')}" in quests.STATE.done_groups:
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
    STATE.reopened = False
    STATE.phase = None
    STATE.last_tick = now


def tick(
    view,
    login,
    watching,
    now,
    streaks_open=False,
    urgent=False,
    reopen=None,
    due=None,
    high=False,
):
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
            if STATE.cid != view.id:
                _log("%s wird allein geschaut, damit jede Minute zählt", login)
            STATE.cid = view.id
            STATE.minutes = minutes
            STATE.gain_at = now
            STATE.reopened = False
            STATE.resume_at = now
            STATE.phase = SINGLE
            STATE.phase_at = now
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
                STATE.reopened = False
                _log("Serienpause vorbei, %s wird wieder allein geschaut", login)
            return
        if minutes > STATE.minutes:
            STATE.minutes = minutes
            STATE.gain_at = now
            if STATE.reopened:
                _log("Minuten zählen bei %s wieder", login)
            STATE.reopened = False
        elif not fresh_valid(view.id, now):
            STATE.gain_at += elapsed
        elif now - STATE.gain_at >= GIVE_UP_SECONDS:
            _defer(view, now)
            return
        elif now - STATE.gain_at >= STALL_SECONDS and not STATE.reopened:
            STATE.reopened = True
            _log(
                "bei %s seit %d Minuten keine neue Minute, Kanal wird neu geöffnet",
                login,
                (now - STATE.gain_at) // 60,
            )
            if reopen is not None:
                reopen(login)
        remaining = view.remaining_minutes()
        if not streaks_open or (
            remaining is not None and remaining <= NEAR_DONE_MINUTES
        ):
            return
        alone = now - STATE.resume_at
        if due is not None:
            start = due is True and alone >= (
                HIGH_MIN_ALONE_SECONDS if high else MIN_ALONE_SECONDS
            )
        else:
            start = alone >= SINGLE_MIN_SECONDS or (
                urgent and alone >= URGENT_MIN_SECONDS
            )
        if start:
            STATE.phase = PAUSE
            STATE.phase_at = now
            _log("%s: Pause für offene Serien", login)


def _defer(view, now):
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


def done_groups(response, cid):
    """Ids of the groups Twitch reports as claimed or fulfilled."""
    from TwitchChannelPointsMiner.eranio import quests

    data = response.get("data") if isinstance(response, dict) else None
    listed = data.get("channelDropCampaignsProgress") if isinstance(data, dict) else None
    done = []
    for campaign in listed if isinstance(listed, list) else []:
        if not isinstance(campaign, dict) or str(campaign.get("id")) != cid:
            continue
        for group in campaign.get("rewardGroups") or []:
            own = group.get("self") if isinstance(group, dict) else None
            criteria = (group.get("progressCriteria") or {}) if own else {}
            if criteria.get("isRepeatable") or criteria.get("repeatableConfig"):
                continue
            if (
                isinstance(own, dict)
                and own.get("status") in quests.DONE_STATUSES
                and group.get("id")
            ):
                done.append(str(group["id"]))
    return done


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
    from TwitchChannelPointsMiner.eranio import quests

    quests.note_done(cid, done_groups(response, cid))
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

"""Live check of the allowed channels of channel-bound drop campaigns.

A campaign that only counts on certain channels is found by the base only on a
category refresh. This module looks, at most every ``CHECK_SECONDS``, at the
allowed channels of the ranked campaigns (one Twitch request per 100 channels,
on the shared pool of online_check, no thread of its own, no PubSub topics for
channels that are not live) and takes a live channel into the miner like a
quest channel (quests.ensure_streamers), so it is watched at once.
"""

import logging
import threading

from TwitchChannelPointsMiner.eranio import online_check, quests

logger = logging.getLogger(__name__)

MAX_CHANNELS = 50
CHECK_SECONDS = 5 * 60
CHUNK = 100


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.live = set()
        self.checked = set()


STATE = State()


def reset():
    STATE.__init__()


def wanted_logins(ranked_views):
    """Allowed channels of the ranked channel-bound campaigns, at most MAX_CHANNELS."""
    logins = []
    for view in ranked_views:
        if getattr(view, "quest_channel", False) or not view.channels:
            continue
        if not view.is_earnable():
            continue
        for login in getattr(view, "channel_logins", []) or []:
            login = str(login or "").lower().strip()
            if login and login not in logins:
                logins.append(login)
    return logins[:MAX_CHANNELS]


def live_logins(twitch):
    with STATE.lock:
        return set(STATE.live)


def _fetch_live(twitch, logins):
    live = set()
    helix = getattr(twitch, "_Twitch__helix_get", None)
    if not callable(helix):
        return None
    for start in range(0, len(logins), CHUNK):
        chunk = logins[start : start + CHUNK]
        response = helix("streams", {"user_login": chunk, "first": CHUNK})
        data = response.get("data") if isinstance(response, dict) else None
        if data is None:
            return None
        for stream in data:
            if isinstance(stream, dict) and stream.get("type", "live") == "live":
                login = str(stream.get("user_login") or "").lower()
                if login:
                    live.add(login)
    return live


def check(twitch, ranked_views):
    """Queue a live check of the allowed channels (rate limited, never blocks)."""
    logins = wanted_logins(ranked_views)
    if not callable(getattr(twitch, "_Twitch__helix_get", None)):
        return False
    if not logins:
        with STATE.lock:
            STATE.live = set()
        return False

    def job():
        live = _fetch_live(twitch, logins)
        if live is None:
            return
        with STATE.lock:
            STATE.live = live
            STATE.checked = set(logins)
        if live:
            quests.ensure_streamers(sorted(live))

    return online_check.submit_job("channel-watch", job, CHECK_SECONDS)

"""Campaigns of followed live channels, found without watching them first.

Twitch lists the campaigns bound to a channel (a channel badge for example)
only for a viewer who already watched there. This module asks for them
directly: DropChannelCampaignsProgress, up to ``BATCH`` channels per request.
Only followed or configured channels that are live right now are asked about.

- Every ``INTERVAL_SECONDS``, and once shortly after a channel went live
  (several channels in that window share one run).
- The run happens on the shared pool of online_check, never in the minute
  watcher; no lock is held while the request is out.
- Any failure (429, error, an answer of another shape, a query Twitch no
  longer knows) pulls the module back for a while. What was found stays and
  nothing else changes.
- A found campaign stays until its end or until everything in it is claimed,
  also when its channel goes offline. The inventory wins when it lists the
  same campaign (see quests.merged_quests).
"""

import copy
import logging
import threading
from datetime import datetime

from TwitchChannelPointsMiner.classes.entities.Streamer import is_drop_discovered
from TwitchChannelPointsMiner.eranio import online_check, quests

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 15 * 60
STATE_INTERVAL_SECONDS = 3600
STATE_FIRST_SECONDS = 180
STATE_MAX = 20
LIVE_DELAY_SECONDS = 90
BATCH = 20
BACKOFF_START_SECONDS = 30 * 60
BACKOFF_MAX_SECONDS = 4 * 3600
RETIRE_SECONDS = 6 * 3600
OPERATION = "DropChannelCampaignsProgress"
REQUEST = {
    "operationName": OPERATION,
    "variables": {"channelID": None},
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "3d9ce923899cbab5d7a8481da4e9918b1982a987bac68ac4347b5cf925a1d523",
        }
    },
}


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.found = {}
        self.last_run = None
        self.last_state = None
        self.first_seen = None
        self.state_running = False
        self.asked_at = {}
        self.live_due = None
        self.backoff_until = 0
        self.failures = 0
        self.running = False


STATE = State()


def reset():
    with STATE.lock:
        STATE.reset()
    quests.set_found({})


def note_live(streamer, now=None):
    import time

    if is_drop_discovered(streamer):
        return

    now = time.time() if now is None else now
    with STATE.lock:
        if STATE.live_due is None:
            STATE.live_due = now + LIVE_DELAY_SECONDS


def due(now):
    with STATE.lock:
        if STATE.running or now < STATE.backoff_until:
            return False
        if STATE.live_due is not None and now >= STATE.live_due:
            return True
        return STATE.last_run is None or now - STATE.last_run >= INTERVAL_SECONDS


def live_channels(streamers):
    channels = {}
    for streamer in streamers or []:
        if getattr(streamer, "is_online", False) is not True:
            continue
        if is_drop_discovered(streamer):
            continue
        channel_id = str(getattr(streamer, "channel_id", "") or "")
        login = str(getattr(streamer, "username", "") or "").lower()
        if channel_id and channel_id not in channels:
            channels[channel_id] = login
    return channels


def known_logins(streamers):
    logins = {}
    for streamer in streamers or []:
        channel_id = str(getattr(streamer, "channel_id", "") or "")
        login = str(getattr(streamer, "username", "") or "").lower()
        if channel_id and login:
            logins[channel_id] = login
    return logins


def maybe_run(twitch, streamers, now, enabled=True):
    """Start a run on the pool when one is due. Returns whether it was queued."""
    if not enabled or getattr(twitch, "gql", None) is None:
        return False
    if not due(now):
        return False
    channels = live_channels(streamers)
    if not channels:
        return False
    logins = known_logins(streamers)
    with STATE.lock:
        if STATE.running:
            return False
        STATE.running = True
        STATE.last_run = now
        STATE.live_due = None

    def job():
        try:
            run(twitch.gql, channels, logins, now)
        finally:
            with STATE.lock:
                STATE.running = False

    queued = online_check.submit_job("channel-badges", job, 30)
    if not queued:
        with STATE.lock:
            STATE.running = False
            STATE.last_run = None
    return queued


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
    if first:
        logger.info("Kanal-Abzeichen: Abfrage pausiert (%s)", reason)
    else:
        logger.debug("Kanal-Abzeichen: Abfrage pausiert (%s)", reason)


def _unknown_query(response):
    for error in response.get("errors") or []:
        message = str(error.get("message") if isinstance(error, dict) else error)
        if "PersistedQueryNotFound" in message:
            return True
    return False


def convert(campaign, logins, now_dt):
    """A found campaign as a Quest, or None when it does not count."""
    if not isinstance(campaign, dict) or not campaign.get("id"):
        return None
    ends = quests._parse(campaign.get("endAt"))
    starts = quests._parse(campaign.get("startAt"))
    if ends is None or ends <= now_dt or (starts is not None and starts > now_dt):
        return None
    prepared = copy.copy(campaign)
    groups = []
    for group in campaign.get("rewardGroups") or []:
        if not isinstance(group, dict):
            continue
        criteria = group.get("progressCriteria")
        if isinstance(criteria, dict) and criteria.get("isRepeatable") is True:
            continue
        groups.append(group)
    prepared["rewardGroups"] = groups
    quest = quests.build_quest(prepared, prepared, now_dt)
    if quest is None or not quest.channels:
        return None
    for channel_id, login in list(quest.channels.items()):
        if not login and logins.get(channel_id):
            quest.channels[channel_id] = logins[channel_id]
    return quest


def run(gql, channels, logins, now):
    from TwitchChannelPointsMiner.utils.AttemptStrategy import AttemptStrategy

    now_dt = datetime.utcnow()
    logins = {**channels, **logins}
    ids = list(channels)
    fresh = {}
    seen = set()
    for start in range(0, len(ids), BATCH):
        chunk = ids[start : start + BATCH]
        operations = []
        for channel_id in chunk:
            operation = copy.deepcopy(REQUEST)
            operation["variables"] = {"channelID": channel_id}
            operations.append(operation)
        try:
            responses = gql.post_gql_request_batch_raw(
                OPERATION, operations, AttemptStrategy(attempts=1)
            )
        except Exception as error:
            _fail(now, type(error).__name__)
            break
        if not isinstance(responses, list) or len(responses) != len(chunk):
            _fail(now, "unerwartete Antwort")
            break
        broken = False
        for response in responses:
            data = response.get("data") if isinstance(response, dict) else None
            if not isinstance(data, dict):
                if isinstance(response, dict) and _unknown_query(response):
                    _fail(now, "Abfrage unbekannt", retire=True)
                else:
                    _fail(now, "fremde Antwort")
                broken = True
                break
            listed = data.get("channelDropCampaignsProgress")
            if listed is None:
                continue
            if not isinstance(listed, list):
                _fail(now, "fremde Antwort")
                broken = True
                break
            for campaign in listed:
                if isinstance(campaign, dict) and campaign.get("id"):
                    seen.add(str(campaign["id"]))
                try:
                    quest = convert(campaign, logins, now_dt)
                except Exception:
                    logger.debug(
                        "Kanal-Abzeichen: Kampagne nicht lesbar", exc_info=True
                    )
                    continue
                if quest is not None:
                    fresh[quest.id] = quest
        if broken:
            break
    else:
        with STATE.lock:
            STATE.failures = 0
            STATE.backoff_until = 0
        _merge(fresh, seen, now_dt)
        return
    if fresh:
        _merge(fresh, set(), now_dt)


def _merge(fresh, seen, now_dt):
    with STATE.lock:
        merged = {
            cid: quest
            for cid, quest in STATE.found.items()
            if quest.end_at is not None
            and quest.end_at > now_dt
            and (cid in fresh or cid not in seen)
        }
        added = [cid for cid in fresh if cid not in merged]
        merged.update(fresh)
        STATE.found = merged
        snapshot = dict(merged)
    quests.set_found(snapshot)
    if added:
        logger.info(
            "Kanal-Abzeichen: %d Kampagne(n) gefunden (%s)",
            len(added),
            ", ".join(fresh[cid].name for cid in added),
        )


def open_campaign_ids(carried=()):
    """Campaigns with an open reward: the found ones and old list entries."""
    with STATE.lock:
        found = list(STATE.found.values())
    ids = [q.id for q in found if any(not d.is_claimed for d in q.drops)]
    return list(dict.fromkeys([*ids, *map(str, carried)]))


def state_due(now):
    with STATE.lock:
        if STATE.state_running or now < STATE.backoff_until:
            return False
        if STATE.first_seen is None:
            STATE.first_seen = now
        if STATE.last_state is None:
            return now - STATE.first_seen >= STATE_FIRST_SECONDS
        return now - STATE.last_state >= STATE_INTERVAL_SECONDS


def maybe_state(twitch, campaign_ids, now, enabled=True):
    """Once an hour read the state of the known open campaigns by id, whether
    their channel is live or not (at most STATE_MAX per run, the longest
    unasked first). Returns whether a run was queued."""
    if not enabled or getattr(twitch, "gql", None) is None:
        return False
    if not state_due(now) or not campaign_ids:
        return False
    with STATE.lock:
        ids = sorted(campaign_ids, key=lambda c: STATE.asked_at.get(c, 0))[:STATE_MAX]
        STATE.state_running = True
        STATE.last_state = now

    def job():
        try:
            read_states(twitch.gql, ids, now)
        finally:
            with STATE.lock:
                STATE.state_running = False

    queued = online_check.submit_job("campaign-state", job, 30)
    if not queued:
        with STATE.lock:
            STATE.state_running = False
            STATE.last_state = None
    return queued


def read_states(gql, ids, now):
    from TwitchChannelPointsMiner.utils.AttemptStrategy import AttemptStrategy

    operations = [
        {
            "operationName": "EranioCampaignState",
            "query": (
                "query EranioCampaignState($id: ID!) {"
                "dropsCampaign(id: $id) {"
                "id endAt rewardGroups {"
                "id name self { status currentMinutesWatched grantCount } "
                "progressCriteria { requirementType requirements { minutesWatched subs } } "
                "rewards { name }"
                "}"
                "}"
                "}"
            ),
            "variables": {"id": cid},
        }
        for cid in ids
    ]
    try:
        responses = gql.post_gql_request_batch_raw(
            "EranioCampaignState", operations, AttemptStrategy(attempts=1)
        )
    except Exception as error:
        _fail(now, type(error).__name__)
        return
    if not isinstance(responses, list) or len(responses) != len(ids):
        _fail(now, "unerwartete Antwort")
        return
    parsed = {}
    for cid, response in zip(ids, responses):
        data = response.get("data") if isinstance(response, dict) else None
        campaign = data.get("dropsCampaign") if isinstance(data, dict) else None
        if campaign is None and isinstance(data, dict):
            continue
        groups = campaign.get("rewardGroups") if isinstance(campaign, dict) else None
        if not isinstance(groups, list):
            _fail(now, "fremde Antwort")
            return
        parsed[cid] = groups
    with STATE.lock:
        STATE.failures = 0
        STATE.backoff_until = 0
        for cid in ids:
            STATE.asked_at[cid] = now
        found = dict(STATE.found)
    for cid, groups in parsed.items():
        quests.apply_state(cid, groups, found.get(cid))

import copy
import logging
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 10 * 60
DETAILS_SECONDS = 6 * 3600
CLAIM_RETRY_SECONDS = 60 * 60
MAX_CHANNELS = 15
CATEGORY_SLOTS = 3
PREFERRED_SLUGS = ("just-chatting", "djs", "music", "special-events")
DONE_STATUSES = frozenset(["CLAIMED", "FULFILLED", "EXPIRED"])
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

INVENTORY_REQUEST = {
    "operationName": "ViewerRewardDropInventory",
    "variables": {},
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "27e5625f916e910002e293a16fca17a9082848bd48d49c0f8aa34cdfd76ea5e5",
        }
    },
}


def _slugify(value):
    from TwitchChannelPointsMiner.eranio.drops import slugify

    return slugify(value)


def _parse(value):
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _count(value):
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def sub_label(subs):
    if subs <= 0:
        return None
    if subs == 1:
        return "Sub nötig"
    return f"{subs} Subs nötig, auch verschenkt"


class QuestDrop:
    def __init__(
        self,
        group_id,
        name,
        benefit,
        image,
        minutes,
        watched,
        claimed,
        subs,
        waiting,
    ):
        self.id = group_id
        self.name = name
        self.benefit = benefit
        self.image = image
        self.minutes_required = minutes
        self.current_minutes_watched = min(watched, minutes) if minutes else 0
        self.is_claimed = claimed
        self.requires_subscription = subs > 0
        self.subs_required = subs
        self.has_preconditions_met = False if waiting else True
        self.start_at = None
        self.badge = False
        self.day_text = None
        self.repeat_times = 1
        self.repeat_done = 0
        self.goal_today = False


class Quest:
    def __init__(self, campaign_id, name):
        self.id = campaign_id
        self.name = name
        self.drops = []
        self.channels = {}
        self.category_slugs = []
        self.claimable = []
        self.grants = {}
        self.game = None
        self.end_at = None
        self.repeating = False
        self.next_at = None

    @property
    def channel_quest(self):
        return bool(self.channels)

    def sub_label(self):
        open_subs = [
            d.subs_required
            for d in self.drops
            if d.requires_subscription and not d.is_claimed
        ]
        return sub_label(max(open_subs)) if open_subs else None

    def remaining(self):
        values = [
            d.minutes_required - d.current_minutes_watched
            for d in self.drops
            if not d.is_claimed
            and not d.requires_subscription
            and d.minutes_required > 0
            and d.has_preconditions_met is not False
        ]
        return min(values) if values else None


class State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.lock = threading.Lock()
        self.configured = False
        self.miner = None
        self.quests = {}
        self.found = {}
        self.done_groups = set()
        self.group_info = {}
        self.minutes = {}
        self.details = {}
        self.last_refresh = 0
        self.claim_tries = {}
        self.claimed = set()
        self.added = set()
        self.adding = False
        self.adding_lock = threading.Lock()


STATE = State()


def configure(miner=None):
    STATE.reset()
    STATE.configured = True
    STATE.miner = miner


def build_quest(campaign, info, now):
    campaign_id = str(campaign["id"])
    info_groups = {
        str(g.get("id")): g
        for g in info.get("rewardGroups") or []
        if isinstance(g, dict)
    }
    quest = Quest(campaign_id, campaign.get("name") or campaign_id)
    if isinstance(info.get("game"), dict):
        quest.game = dict(info["game"])
    quest.end_at = _parse(info.get("endAt") or campaign.get("endAt"))
    groups = [g for g in campaign.get("rewardGroups") or [] if isinstance(g, dict)]
    seen = {str(g.get("id")) for g in groups}
    groups += [g for gid, g in info_groups.items() if gid not in seen]
    for group in groups:
        if not isinstance(group, dict) or not group.get("id"):
            continue
        group_id = str(group["id"])
        detail = info_groups.get(group_id) or {}
        criteria = (
            detail.get("progressCriteria") or group.get("progressCriteria") or {}
        )
        requirements = criteria.get("requirements") or {}
        kind = criteria.get("requirementType")
        minutes = _count(requirements.get("minutesWatched"))
        subs = _count(requirements.get("subs"))
        if kind == "WATCH" and minutes <= 0:
            continue
        if kind not in ("WATCH", "SUB"):
            continue
        own = group.get("self") or {}
        status = own.get("status")
        repeat = (group.get("progressCriteria") or {}).get("repeatableConfig")
        times = max(_count((repeat or {}).get("repeatableTimes")), 1)
        grants = _count(own.get("grantCount"))
        claimed = status in DONE_STATUSES or grants >= times
        if kind == "WATCH" and times > 1:
            quest.repeating = True
        window = own.get("currentWindow") or {}
        expires = _parse(window.get("expiresAt"))
        window_open = expires is None or expires > now
        watched = _count(own.get("currentMinutesWatched")) if window_open else 0
        next_at = _parse(own.get("nextEligibleAt"))
        waiting = (next_at is not None and next_at > now) or (
            kind == "WATCH" and minutes and watched >= minutes and not claimed
        )
        if status == "CLAIMABLE":
            quest.claimable.append(group_id)
            quest.grants[group_id] = grants
            waiting = True
        if waiting and not claimed:
            until = next_at if next_at is not None and next_at > now else expires
            if until is not None and until > now:
                quest.next_at = (
                    until if quest.next_at is None else min(quest.next_at, until)
                )
        rewards = [r for r in group.get("rewards") or [] if isinstance(r, dict)]
        reward = rewards[0] if rewards else {}
        quest_drop = QuestDrop(
            group_id,
            detail.get("name") or group.get("name") or reward.get("name"),
            reward.get("name"),
            reward.get("thumbnailURL"),
            minutes if kind == "WATCH" else 0,
            watched,
            claimed,
            subs if kind == "SUB" else 0,
            waiting,
        )
        quest_drop.badge = any(
            isinstance(r, dict) and r.get("distributionType") == "BADGE"
            for source in (group, detail)
            for r in source.get("rewards") or []
        )
        if kind == "WATCH" and times > 1:
            quest_drop.repeat_times = times
            quest_drop.repeat_done = min(grants, times)
            quest_drop.goal_today = bool(
                not claimed
                and minutes
                and (
                    status == "CLAIMABLE"
                    or watched >= minutes
                    or (next_at is not None and next_at > now)
                )
            )
            if claimed:
                quest_drop.day_text = f"Alle {times} Tage erledigt"
            else:
                granted_today = next_at is not None and next_at > now
                current = min(max(grants if granted_today else grants + 1, 1), times)
                state = ", heute erledigt" if quest_drop.goal_today else ""
                quest_drop.day_text = f"Tag {current} von {times}{state}"
        quest.drops.append(quest_drop)
        if kind == "WATCH":
            for channel in criteria.get("channels") or []:
                if isinstance(channel, dict) and channel.get("id"):
                    quest.channels[str(channel["id"])] = str(
                        channel.get("login") or ""
                    ).lower()
            for category in criteria.get("categories") or []:
                if isinstance(category, dict):
                    slug = _slugify(
                        category.get("displayName") or category.get("name")
                    )
                    if slug and slug not in quest.category_slugs:
                        quest.category_slugs.append(slug)
    return quest if quest.drops else None


def build_quests(inventory, details, now):
    quests = {}
    campaigns = (
        (((inventory or {}).get("data") or {}).get("currentUser") or {}).get(
            "inventory"
        )
        or {}
    ).get("viewerRewardDropCampaignsInProgress") or []
    for campaign in campaigns:
        if not isinstance(campaign, dict) or not campaign.get("id"):
            continue
        campaign_id = str(campaign["id"])
        quest = build_quest(campaign, details.get(campaign_id) or {}, now)
        if quest is not None:
            quests[campaign_id] = quest
    return quests


def refresh(twitch, now=None):
    if not STATE.configured:
        return
    current = time.time() if now is None else now
    if current - STATE.last_refresh < REFRESH_SECONDS:
        return
    STATE.last_refresh = current
    gql = getattr(twitch, "gql", None)
    if gql is None:
        return
    try:
        inventory = gql.post_gql_request_raw(
            INVENTORY_REQUEST["operationName"], copy.deepcopy(INVENTORY_REQUEST)
        )
    except Exception:
        logger.warning("Quests: Inventar bei Twitch nicht lesbar", exc_info=True)
        return
    campaigns = (
        (((inventory or {}).get("data") or {}).get("currentUser") or {}).get(
            "inventory"
        )
        or {}
    ).get("viewerRewardDropCampaignsInProgress") or []
    for campaign in campaigns:
        campaign_id = str((campaign or {}).get("id") or "")
        if not campaign_id:
            continue
        known = STATE.details.get(campaign_id)
        if known and current - known[0] < DETAILS_SECONDS:
            continue
        try:
            answer = gql.post_gql_request_raw(
                "EranioQuestDetails",
                {
                    "operationName": "EranioQuestDetails",
                    "query": (
                        "query EranioQuestDetails($id: ID!) {"
                        "dropsCampaign(id: $id) {"
                        "id name status endAt game { id displayName slug boxArtURL } "
                        "rewardGroups {"
                        "id name "
                        "progressCriteria {"
                        "requirementType requirements { minutesWatched subs } "
                        "channels { id login } categories { id displayName }"
                        "} "
                        "rewards { id name distributionType thumbnailURL }"
                        "}"
                        "}"
                        "}"
                    ),
                    "variables": {"id": campaign_id},
                },
            )
            info = ((answer or {}).get("data") or {}).get("dropsCampaign") or {}
            STATE.details[campaign_id] = (current, info)
        except Exception:
            logger.warning(
                "Quests: Details zu %s nicht lesbar", campaign_id, exc_info=True
            )
    details = {key: value[1] for key, value in STATE.details.items()}
    quests = build_quests(inventory, details, datetime.utcnow())
    with STATE.lock:
        changed = set(quests) != set(STATE.quests)
        STATE.quests = quests
    if changed:
        bound = [q for q in quests.values() if q.channel_quest]
        logger.info(
            "Quests geladen: %s, davon %s an Kanäle gebunden (%s)",
            len(quests),
            len(bound),
            ", ".join(sorted({l for q in bound for l in q.channels.values() if l})),
        )
    _claim(twitch, quests, current)


def _claim_key(quest, group_id):
    return f"questclaim|{quest.id}|{group_id}|{quest.grants.get(group_id, 0)}"


def _already_claimed(key):
    if key in STATE.claimed:
        return True
    try:
        from TwitchChannelPointsMiner.eranio import analytics_store

        db = analytics_store.STATE.db
        if db is not None:
            row = db.reader().execute(
                "SELECT 1 FROM eranio_notify_sent WHERE schluessel = ?", (key,)
            ).fetchone()
            return row is not None
    except Exception:
        pass
    return False


def _remember_claimed(key, now):
    STATE.claimed.add(key)
    try:
        from TwitchChannelPointsMiner.eranio import analytics_store

        db = analytics_store.STATE.db
        if db is not None:
            db.notify_claim(key, "questclaim", now)
    except Exception:
        logger.debug("Quests: Abholung nicht gemerkt", exc_info=True)


def _claim(twitch, quests, now):
    gql = getattr(twitch, "gql", None)
    login = getattr(twitch, "twitch_login", None)
    if gql is None or login is None:
        return
    try:
        user_id = login.get_user_id()
    except Exception:
        return
    for quest in quests.values():
        for group_id in quest.claimable:
            key = f"{quest.id}#{group_id}"
            claim_key = _claim_key(quest, group_id)
            if _already_claimed(claim_key):
                continue
            if now - STATE.claim_tries.get(key, 0) < CLAIM_RETRY_SECONDS:
                continue
            STATE.claim_tries[key] = now
            try:
                response = gql.claim_drop_rewards(f"{user_id}#{quest.id}#{group_id}")
            except Exception:
                logger.debug("Quests: Abholen fehlgeschlagen", exc_info=True)
                continue
            status = getattr(response, "status", None)
            if status not in ("ELIGIBLE_FOR_ALL", "DROP_INSTANCE_ALREADY_CLAIMED"):
                logger.debug("Quests: Abholen von %s nicht angenommen (%s)", quest.name, status)
                continue
            _remember_claimed(claim_key, now)
            if status == "ELIGIBLE_FOR_ALL":
                logger.info("Quest %s: Belohnung abgeholt", quest.name)
                _keep_claimed(quest, group_id, now)


def _keep_claimed(quest, group_id, now):
    try:
        from TwitchChannelPointsMiner.eranio import drops_claimed

        drop = next((d for d in quest.drops if d.id == group_id), None)
        name = getattr(drop, "benefit", None) or getattr(drop, "name", None)
        game = (quest.game or {}).get("displayName") if isinstance(quest.game, dict) else None
        drops_claimed.record(
            f"{quest.id}#{group_id}#{quest.grants.get(group_id, 0)}",
            name=name,
            benefits=[name] if name else None,
            campaign=quest.name,
            campaign_id=quest.id,
            game=game,
            now=now,
        )
    except Exception:
        logger.debug("Quests: Abholung nicht dauerhaft notiert", exc_info=True)


def note_done_ids(keys):
    with STATE.lock:
        STATE.done_groups.update(str(k) for k in keys)


def note_done(campaign_id, group_ids):
    with STATE.lock:
        STATE.done_groups.update(f"{campaign_id}#{g}" for g in group_ids)


def _keep_forward(quest):
    """Claimed groups stay claimed, minutes of a one-time quest never fall.

    A quest over several days is left alone: its claim counts for one day."""
    if quest.repeating:
        return
    with STATE.lock:
        for drop in quest.drops:
            key = f"{quest.id}#{drop.id}"
            if drop.is_claimed:
                STATE.done_groups.add(key)
            elif key in STATE.done_groups:
                drop.is_claimed = True
            if drop.minutes_required <= 0:
                continue
            if drop.is_claimed:
                drop.current_minutes_watched = drop.minutes_required
                STATE.minutes[key] = drop.minutes_required
                continue
            best = max(drop.current_minutes_watched, STATE.minutes.get(key, 0))
            drop.current_minutes_watched = min(best, drop.minutes_required)
            STATE.minutes[key] = drop.current_minutes_watched


def apply_state(campaign_id, groups, quest=None, repeating=False):
    """Book what an id query of a campaign says: claimed groups and minutes.

    A quest over several days (known from the found quest, or told by the
    caller for an old list entry) is left alone."""
    if (quest is not None and quest.repeating) or repeating:
        return
    info = []
    done = []
    for group in groups:
        if not isinstance(group, dict) or not group.get("id"):
            continue
        gid = str(group["id"])
        own = group.get("self") if isinstance(group.get("self"), dict) else {}
        criteria = group.get("progressCriteria") or {}
        if criteria.get("isRepeatable") or criteria.get("repeatableConfig"):
            continue
        requirements = criteria.get("requirements") or {}
        names = [
            str(r.get("name"))
            for r in group.get("rewards") or []
            if isinstance(r, dict) and r.get("name")
        ]
        minutes = _count(requirements.get("minutesWatched"))
        info.append({"id": gid, "minutes": minutes, "names": names})
        if own.get("status") in DONE_STATUSES:
            done.append(gid)
        value = own.get("currentMinutesWatched")
        if isinstance(value, int) and not isinstance(value, bool) and minutes:
            with STATE.lock:
                key = f"{campaign_id}#{gid}"
                STATE.minutes[key] = max(STATE.minutes.get(key, 0), min(value, minutes))
    with STATE.lock:
        STATE.group_info[campaign_id] = info
    note_done(campaign_id, done)


def set_found(found):
    with STATE.lock:
        STATE.found = dict(found)


def merged_quests():
    with STATE.lock:
        merged = dict(STATE.found)
        merged.update(STATE.quests)
    return merged


def patch_views(views, options=None):
    creators = (options or {}).get("creator_quests", True) is not False
    quests = merged_quests()
    for view in views:
        quest = quests.get(view.id)
        view.quest_channel = False
        view.quest_slugs = []
        view.sub_hint = None
        view.channel_logins = []
        view.creator_off = False
        if quest is None:
            continue
        _keep_forward(quest)
        view.quest = True
        view.sub_hint = quest.sub_label()
        if quest.repeating:
            view.repeating = True
        view.drops = list(quest.drops)
        view.total_drops = len(view.drops)
        view.future_drops = 0
        if quest.remaining() is None and quest.next_at is not None:
            view.next_start = quest.next_at
        if quest.channel_quest:
            view.quest_channel = True
            view.creator_off = not creators
            view.channels = list(quest.channels)
            view.channel_logins = [l for l in quest.channels.values() if l]
        else:
            view.quest_slugs = list(quest.category_slugs)
    return views


def category_slugs(view):
    slugs = list(getattr(view, "quest_slugs", None) or [])
    preferred = [s for s in PREFERRED_SLUGS if s in slugs]
    rest = [s for s in slugs if s not in preferred]
    return (preferred + rest)[:CATEGORY_SLOTS]


def wanted_logins(ranked_views):
    logins = []
    for view in ranked_views:
        if not getattr(view, "quest_channel", False) or not view.is_earnable():
            continue
        for login in getattr(view, "channel_logins", []) or []:
            if login and login not in logins:
                logins.append(login)
    return logins[:MAX_CHANNELS]


def ensure_streamers(logins):
    miner = STATE.miner
    if miner is None:
        return
    # Checking and marking "adding" is one step: two callers (channel watch
    # and the drop sync) cannot both start an add run for the same channels.
    with STATE.adding_lock:
        if STATE.adding:
            return
        tracked = {getattr(s, "username", "") for s in getattr(miner, "streamers", [])}
        missing = [l for l in logins if l not in tracked and l not in STATE.added]
        if not missing:
            return
        STATE.adding = True

    def run():
        try:
            miner.add_streamers(missing)
            STATE.added.update(missing)
            logger.info("Quest-Kanäle aufgenommen: %s", ", ".join(missing))
        except RuntimeError as error:
            logger.info("Quest-Kanäle folgen nach dem Start (%s)", error)
        except Exception:
            logger.warning("Quests: Kanäle nicht aufgenommen", exc_info=True)
        finally:
            with STATE.adding_lock:
                STATE.adding = False

    threading.Thread(target=run, name="eranio-quest-channels", daemon=True).start()


def extra_campaigns(known_ids):
    quests = list(merged_quests().values())
    extra = []
    for quest in quests:
        if quest.id in known_ids or not quest.channel_quest:
            continue
        extra.append(
            SimpleNamespace(
                id=quest.id,
                name=quest.name,
                game=quest.game or {"displayName": "Quest"},
                reward_categories=[],
                end_at=quest.end_at,
                start_at=None,
                drops=[],
                channels=[],
            )
        )
    return extra

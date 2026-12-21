"""Permanent archive of drop campaigns and of credited drops Twitch reports.

Campaigns: every campaign and quest the miner ever sees is kept once per
campaign id in ``eranio_drop_campaigns`` (game, name, start, end, status, rewards
with type and minutes, account needed, channel limit, first and last sight).
Nothing is deleted.  ``game_rhythm`` answers per game when campaigns started
before and how far apart they were.

Credited drops: rewards the inventory reports as claimed that the miner did not
claim itself (claimed on twitch.tv, awarded game event drops, a gap while the
miner was not running) are written once to ``eranio_drops_backfilled``.  The
time is Twitch's award time where it gives one, otherwise the first sight.
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

SEEN_REFRESH_SECONDS = 3600


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.signatures = {}
        self.known_drops = None
        self.db_id = None


STATE = State()


def _database():
    try:
        from TwitchChannelPointsMiner.eranio import analytics_store

        return analytics_store.STATE.db
    except Exception:
        return None


def _epoch(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _status(start, end, now):
    if end is not None and end <= now:
        return "EXPIRED"
    if start is not None and start > now:
        return "UPCOMING"
    return "ACTIVE"


def _rewards(view):
    rewards = []
    for drop in getattr(view, "drops", None) or []:
        types = sorted(getattr(drop, "reward_types", None) or [])
        if getattr(drop, "badge", False) is True and "BADGE" not in types:
            types.append("BADGE")
        rewards.append(
            {
                "id": str(getattr(drop, "id", "") or ""),
                "name": getattr(drop, "benefit", None) or getattr(drop, "name", None),
                "typen": types,
                "minuten": int(getattr(drop, "minutes_required", 0) or 0),
            }
        )
    return rewards


def campaign_row(view, now):
    start = _epoch(getattr(view, "start_at", None))
    end = _epoch(getattr(view, "end_at", None))
    account = None
    try:
        account = 0 if view.link_free() else 1
    except Exception:
        pass
    rewards = _rewards(view)
    return {
        "id": str(view.id),
        "game": getattr(view, "game_name", None),
        "game_id": getattr(view, "game_id", None),
        "name": getattr(view, "name", None),
        "start": start,
        "end": end,
        "status": _status(start, end, now),
        "quest": 1 if getattr(view, "quest", False) else 0,
        "drops": max(len(rewards), int(getattr(view, "total_drops", 0) or 0)),
        "rewards": json.dumps(rewards, ensure_ascii=False),
        "account": account,
        "channels": len(getattr(view, "channels", None) or []),
    }


def observe_views(views, now=None):
    """Keeps every campaign of the published views; writes only what changed."""

    db = _database()
    if db is None:
        return 0
    now = time.time() if now is None else now
    written = 0
    with STATE.lock:
        if STATE.db_id != id(db):
            STATE.db_id = id(db)
            STATE.signatures = {}
            STATE.known_drops = None
    for view in views or []:
        try:
            row = campaign_row(view, now)
            signature = tuple(row[key] for key in sorted(row))
            known = STATE.signatures.get(row["id"])
            if known is not None and known[0] == signature and now - known[1] < SEEN_REFRESH_SECONDS:
                continue
            db.campaign_seen(row, now)
            STATE.signatures[row["id"]] = (signature, now)
            written += 1
        except Exception:
            logger.debug("Kampagne nicht archiviert", exc_info=True)
    try:
        backfill_views(db, views, now)
    except Exception:
        logger.debug("Abgeholte Drops nicht nachgetragen", exc_info=True)
    return written


def mark_known(drop_id):
    with STATE.lock:
        if STATE.known_drops is not None:
            STATE.known_drops.add(str(drop_id))


def _known_drops(db):
    with STATE.lock:
        if STATE.known_drops is None:
            STATE.known_drops = set(db.claimed_drop_ids())
        return STATE.known_drops


def backfill_views(db, views, now):
    """Rewards the inventory lists as claimed that no table holds yet."""

    known = _known_drops(db)
    added = 0
    for view in views or []:
        for drop in getattr(view, "drops", None) or []:
            drop_id = str(getattr(drop, "id", "") or "")
            if not drop_id or drop_id in known or getattr(drop, "is_claimed", False) is not True:
                continue
            name = getattr(drop, "benefit", None) or getattr(drop, "name", None)
            badge = bool(getattr(drop, "badge", False))
            if db.drop_backfilled(view.id, drop_id, name, getattr(view, "game_name", None), badge, now, False):
                added += 1
            known.add(drop_id)
    return added


def observe_inventory(inventory, now=None):
    """Awarded game event drops with Twitch's award time (``lastAwardedAt``)."""

    db = _database()
    if db is None or not isinstance(inventory, dict):
        return 0
    now = time.time() if now is None else now
    known = _known_drops(db)
    added = 0
    for reward in inventory.get("gameEventDrops") or []:
        if not isinstance(reward, dict):
            continue
        when = _epoch(reward.get("lastAwardedAt"))
        reward_id = str(reward.get("id") or "").strip()
        name = reward.get("name")
        if when is None or when > now or not reward_id or reward_id in known:
            continue
        known.add(reward_id)
        if name and db.claimed_near(name, when):
            continue
        game = reward.get("game") if isinstance(reward.get("game"), dict) else {}
        try:
            if db.drop_backfilled(
                "gameevent", reward_id, name, game.get("displayName") or game.get("name"), False, when, True
            ):
                added += 1
        except Exception:
            logger.debug("Vergebener Drop nicht nachgetragen", exc_info=True)
    return added


def game_rhythm(db, game):
    """Earlier campaigns of a game with start and end and the mean distance between starts."""

    campaigns = [
        {"id": row["kampagne_id"], "name": row["name"], "start": row["start"], "end": row["ende"], "status": row["status"]}
        for row in db.campaigns_of_game(game)
    ]
    starts = sorted(c["start"] for c in campaigns if c["start"])
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    return {
        "game": game,
        "campaigns": campaigns,
        "mean_gap_days": (sum(gaps) / len(gaps) / 86400.0) if gaps else None,
        "last_start": starts[-1] if starts else None,
    }

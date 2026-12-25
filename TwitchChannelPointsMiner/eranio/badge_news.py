"""Message "new badge available".

Looks, once a minute from the watchdog thread, at the campaign views the drop
module already holds (``drops.STATE.views``: drop campaigns and quests) and
reports every badge reward the first time it is seen as obtainable.  No request
is made here, nothing runs in the minute watcher.

- Global badge: campaign of a game or a Twitch wide quest.  Channel badge:
  quest or drop campaign bound to channels (the channel names are given).
- Condition: minutes to watch (with game or channel), subscription needed,
  gifted subscriptions (count), bits, purchase, event; otherwise "Bedingung
  unbekannt".  Free or not makes no difference, everything is reported.
- Every badge is reported once.  The seen keys are kept in a file
  (``logs/.state/eranio_badges_seen.<account>.json``) and survive restarts.
  The very first look only remembers the stock and reports nothing.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

from TwitchChannelPointsMiner.eranio import notify

logger = logging.getLogger(__name__)

KIND = "badge_new"
MAX_PER_PASS = 10
CHANNELS_SHOWN = 3
PLACEHOLDER_GAMES = ("Quest", "Unbekannt")
KEYWORDS = (
    ("Bits/Cheer", re.compile(r"\b(bits?|cheer\w*)\b", re.IGNORECASE)),
    ("Kauf", re.compile(r"\b(kauf\w*|purchase\w*|buy|bought|bundle|shop)\b", re.IGNORECASE)),
    (
        "Event/Teilnahme",
        re.compile(r"\b(event|teilnahme|teilnehm\w*|participat\w*|attend\w*|raffle|con)\b", re.IGNORECASE),
    ),
)


SEEN_LIMIT = 500


class BadgeNewsState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.path = None
        self.known = None  # None = nothing remembered yet (first look)
        self.seen = {}


STATE = BadgeNewsState()


# -- storage ------------------------------------------------------------------
def configure(path=None):
    with STATE.lock:
        STATE.path = path
        STATE.known = None
    _load()


def _load():
    if not STATE.path:
        return
    try:
        with open(STATE.path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return
    keys = data.get("known") if isinstance(data, dict) else None
    if isinstance(keys, list):
        with STATE.lock:
            STATE.known = {str(key) for key in keys}


def _save():
    if not STATE.path:
        return
    try:
        os.makedirs(os.path.dirname(STATE.path) or ".", exist_ok=True)
        temp = STATE.path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump({"known": sorted(STATE.known or [])}, handle)
        os.replace(temp, STATE.path)
    except OSError:
        logger.debug("Abzeichen-Merkliste nicht gespeichert", exc_info=True)


# -- recognition -----------------------------------------------------------------
def channel_names(view):
    return [str(login) for login in (getattr(view, "channel_logins", None) or []) if login]


def is_channel_badge(view):
    return bool(getattr(view, "quest_channel", False) or getattr(view, "channels", None))


def badge_drops(view):
    """Open rewards of the view that are badges (as Twitch types them, or named
    by the badge list)."""

    open_drops = list(view.open_drops())
    typed = [drop for drop in open_drops if getattr(drop, "badge", False)]
    if typed:
        return typed
    return open_drops if getattr(view, "catalog_badge", False) else []


def condition_of(view, drop):
    subs = int(getattr(drop, "subs_required", 0) or 0)
    if subs > 1:
        return f"Abo verschenken ({subs})"
    if subs == 1 or getattr(drop, "requires_subscription", False):
        return "Abo nötig"
    minutes = int(getattr(drop, "minutes_required", 0) or 0)
    if minutes > 0:
        return f"{minutes} Min. zuschauen"
    text = " ".join(
        str(value or "")
        for value in (getattr(drop, "name", None), getattr(drop, "benefit", None), view.name)
    )
    for label, pattern in KEYWORDS:
        if pattern.search(text):
            return label
    return "Bedingung unbekannt"


def target_of(view, drop):
    """What has to be watched: the game, the quest category or the channels."""

    if getattr(drop, "minutes_required", 0) and not getattr(drop, "requires_subscription", False):
        if is_channel_badge(view):
            return None
        game = str(getattr(view, "game_name", "") or "")
        if game and game not in PLACEHOLDER_GAMES:
            return game
        slugs = list(getattr(view, "quest_slugs", None) or [])
        return ", ".join(slugs[:2]) or None
    return None


def game_of(view):
    game = str(getattr(view, "game_name", "") or "")
    if game and game not in PLACEHOLDER_GAMES:
        return game
    return ", ".join(list(getattr(view, "quest_slugs", None) or [])[:2]) or None


def item_of(view, drop):
    """The badge facts of one reward (shared by "available" and "credited")."""

    channel = is_channel_badge(view)
    return {
        "key": f"{view.id}:{drop.id}",
        "name": str(drop.benefit or drop.name or view.name or "Abzeichen"),
        "image": getattr(drop, "image", None) or None,
        "channel": channel,
        "channels": channel_names(view) if channel else [],
        "game": None if channel else game_of(view),
        "condition": condition_of(view, drop),
        "target": target_of(view, drop),
        "until": view.end_at,
    }


def candidates(views):
    """``[{key, name, image, channel, channels, condition, target, until}]``"""

    found = []
    seen = set()
    for view in views or []:
        try:
            if view.end_at is not None and view.end_at < _now(view.end_at):
                continue
            for drop in badge_drops(view):
                key = f"{view.id}:{drop.id}"
                if key in seen:
                    continue
                seen.add(key)
                found.append(item_of(view, drop))
        except Exception:
            logger.debug("Abzeichen-Erkennung fehlgeschlagen", exc_info=True)
    return found


def remember(items):
    """Keeps the facts of open badges: once credited, Twitch no longer lists the reward."""

    for item in items:
        STATE.seen[str(item.get("name") or "").strip().casefold()] = item
    while len(STATE.seen) > SEEN_LIMIT:
        STATE.seen.pop(next(iter(STATE.seen)))


def _same_name(left, right):
    return str(left or "").strip().casefold() == str(right or "").strip().casefold() != ""


def find_item(name, views=None):
    """The badge named ``name`` from the campaign and quest views (also claimed
    rewards, also ended campaigns), or ``None``.  No request."""

    if views is None:
        from TwitchChannelPointsMiner.eranio import drops

        views = list(getattr(drops.STATE, "views", None) or [])
    for view in views:
        try:
            for drop in getattr(view, "drops", None) or []:
                typed = getattr(drop, "badge", False) or getattr(view, "catalog_badge", False)
                if typed and (_same_name(drop.benefit, name) or _same_name(drop.name, name)):
                    return item_of(view, drop)
        except Exception:
            logger.debug("Abzeichen-Suche fehlgeschlagen", exc_info=True)
    return STATE.seen.get(str(name or "").strip().casefold())


def _now(sample):
    return datetime.now(timezone.utc) if getattr(sample, "tzinfo", None) else datetime.now(timezone.utc).replace(tzinfo=None)


# -- text --------------------------------------------------------------------------
def message_text(item, markdown=False):
    esc = notify.md_escape if markdown else str
    scope = "Kanal-Abzeichen" if item["channel"] else "Globales Abzeichen"
    lines = [f"{scope}: {esc(item['name'])}"]
    if item["channel"]:
        names = item["channels"]
        if names:
            text = ", ".join(names[:CHANNELS_SHOWN])
            if len(names) > CHANNELS_SHOWN:
                text += f" und {len(names) - CHANNELS_SHOWN} weitere"
        else:
            text = "bestimmte Kanäle"
        lines.append(f"Kanal: {esc(text)}")
    condition = esc(item["condition"])
    if item.get("target"):
        condition += f" ({esc(item['target'])})"
    lines.append(f"Bedingung: {condition}")
    if item.get("until") is not None:
        from TwitchChannelPointsMiner.eranio import drops

        until = item["until"]
        if getattr(until, "tzinfo", None):
            until = until.astimezone(timezone.utc).replace(tzinfo=None)
        lines.append(f"Bis: {drops.local_text(until)} (Europe/Berlin)")
    return "\n".join(lines)


def credited_text(name, item=None, when=None, markdown=False):
    """Message "badge credited", built like the "available" message.  Without a
    matching campaign only the name and "Art unbekannt"."""

    esc = notify.md_escape if markdown else str
    if item is None:
        return f"Abzeichen: {esc(name)}  \nArt unbekannt" if markdown else f"Abzeichen: {name}\nArt unbekannt"
    scope = "Kanal-Abzeichen" if item["channel"] else "Globales Abzeichen"
    lines = [f"{scope}: {esc(name)}"]
    if item["channel"]:
        names = item["channels"]
        lines.append(f"Kanal: {esc(', '.join(names[:CHANNELS_SHOWN]) if names else 'bestimmte Kanäle')}")
    elif item.get("game"):
        lines.append(f"Spiel: {esc(item['game'])}")
    lines.append(f"Bedingung: {esc(item['condition'])}")
    from datetime import datetime

    from TwitchChannelPointsMiner.eranio import daily_summary

    stamp = datetime.fromtimestamp(time.time() if when is None else when, daily_summary.zone())
    lines.append(f"Gutgeschrieben: {stamp.strftime('%d.%m.%Y %H:%M')}")
    return "\n".join(lines)


def notify_item(item):
    image = notify.large_badge_image(item.get("image"))
    return notify.emit(
        KIND,
        message_text(item, markdown=bool(image)),
        dedupe=f"badge_new:{item['key']}",
        key=f"badge_new|{item['key']}",
        image=image,
    )


# -- the look ------------------------------------------------------------------------
def check(views=None):
    """One pass.  Returns the badges reported.  The first pass with campaigns
    only remembers the stock."""

    if views is None:
        from TwitchChannelPointsMiner.eranio import drops

        views = list(getattr(drops.STATE, "views", None) or [])
    if not views:
        return []
    items = candidates(views)
    remember(items)
    reporting = notify.configured() and notify.switch_on(KIND)
    with STATE.lock:
        if STATE.known is None:
            STATE.known = {item["key"] for item in items}
            fresh = []
        else:
            fresh = [item for item in items if item["key"] not in STATE.known]
            if not reporting:
                # Nothing can be sent (off or no Gotify): the stock is
                # remembered anyway, otherwise switching it on later would
                # report every old badge at once.
                STATE.known |= {item["key"] for item in items}
    handled = []
    if reporting:
        for item in fresh[:MAX_PER_PASS]:
            sent = notify_item(item)
            if sent or notify.was_sent(f"badge_new|{item['key']}"):
                handled.append(item)
        with STATE.lock:
            # Only what was really reported (or was reported before) counts
            # as known; the rest is tried again in the next pass.
            STATE.known |= {item["key"] for item in handled}
        fresh = handled
    _save()
    return fresh

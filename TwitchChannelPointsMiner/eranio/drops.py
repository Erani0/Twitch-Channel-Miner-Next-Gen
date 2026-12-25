import json
import logging
import os
import re
import threading
import time
import traceback
import unicodedata
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlparse

from TwitchChannelPointsMiner.classes.DropBadgeCatalog import badge_match_reason
from TwitchChannelPointsMiner.classes.entities.Drop import utc_now
from TwitchChannelPointsMiner.classes.entities.Streamer import is_drop_discovered
from TwitchChannelPointsMiner.eranio import (
    badge_heal,
    badge_order,
    channel_badges,
    channel_watch,
    quests,
    selfcheck,
)

logger = logging.getLogger(__name__)

DEFAULT_PATH = "drop_campaigns.json"
RETENTION_DAYS = 14
STATUS_INTERVAL_SECONDS = 15 * 60
WRITE_INTERVAL_SECONDS = 15 * 60
UNRANKED = 10**6
DAILY_STATUS = "heute erledigt, wird täglich neu geprüft"
TOP_GAMES_SEARCHED = 5

HINT = [
    "Diese Datei pflegt der Miner selbst. Er trägt die Drop-Kampagnen ein, die er bei deinen Kanälen, in deinem Inventar und bei den Spielen findet, die er kennt (neue unter die letzte Kampagne desselben Spiels, sonst ans Ende).",
    "status zeigt den Stand: läuft, gerade kein Live-Kanal, heute erledigt (nächster Drop ab ...), pausiert (kein Fortschritt beim Zuschauen), nur mit Abo, Konto nicht verbunden, alles abgeholt oder abgelaufen. Abgelaufene und fertige Einträge löscht der Miner 14 Tage nach Kampagnenende von selbst.",
    "Die Reihenfolge in 'kampagnen' ist die Arbeitsreihenfolge: was oben steht, wird zuerst abgearbeitet. Zum Umsortieren einen Eintrag einfach nach oben oder unten verschieben.",
    "abzeichen_zuerst (unter 'einstellungen', Standard true): Reihenfolge der Gruppen: 1. Abzeichen eines Spiels, 2. normale Drops, 3. Quests (auch mit Abzeichen als Belohnung), 4. Spielkonto nicht verbunden. Innerhalb dieser Gruppen gilt deine Reihenfolge. Auf false = nur deine Reihenfolge.",
    "dringlichkeit_zuerst (unter 'einstellungen', Standard true): In den Gruppen 2 und 3 kommt zuerst, was knapp wird (kleiner Puffer zwischen Restzeit bis zum Ende und nötigen Minuten); Kampagnen mit mehr als 240 Restminuten gehen hinter kürzere und geben ihren Platz alle 30 Minuten frei, wenn kürzere warten. Wirkt nur mit abzeichen_zuerst und innerhalb_spiel_automatisch.",
    "Abschnitt Vorrang (unter 'einstellungen'): kanal_abzeichen und globale_abzeichen (normal, vor_drops, vor_allem; Standard vor_drops und normal) legen fest, wo kostenlose Abzeichen stehen, die man durch Zuschauen bekommt. normal = wie jede andere Kampagne, vor_drops = vor allen anderen Drops (zuerst das Abzeichen mit den wenigsten fehlenden Minuten, das noch zu schaffen ist; ein kurzes unterbricht ein langes, danach geht es dort weiter), vor_allem = zusätzlich vor Serien und Punkten: der Kanal behält seinen Platz und höchstens ein weiterer Kanal läuft daneben. Abos und verschenkte Abos zählen nie als kostenlos. andere_drops_pausieren (Standard false) lässt alle Kampagnen ohne kostenloses Abzeichen warten. vorrang_gilt (unbegrenzt oder bis_zum_tag) und vorrang_bis (Datum, z. B. 2027-01-05, der Tag zählt noch ganz mit): nach dem Datum gelten die Standardwerte von selbst. Fehlen die Schlüssel, gelten die Standardwerte. Dein vorrang bleibt immer darüber.",
    "vorrang: true (je Kampagne in 'kampagnen' oder je Spiel in 'spiele', Standard false): diese Kampagne bzw. alle aktiven Kampagnen des Spiels stehen vor allen Gruppen und vor der Dringlichkeit und werden ganz zu Ende gearbeitet, bevor andere drankommen; untereinander gilt die Reihenfolge der Liste. aktiv: false schaltet sie trotzdem aus.",
    "aktiv: false = wird ausgelassen, bei einer Kampagne oder unter 'spiele' für ein ganzes Spiel. Ein Spiel unter 'spiele' mit 'slug' (der Teil der Twitch-Adresse, z. B. grand-theft-auto-vi) wird bei jedem Durchlauf gezielt nach Drop-Kanälen durchsucht.",
    "zeit_hinweis: steht nur bei kostenlosen Abzeichen mit knapper Zeit. Twitch rechnet nicht jede geschaute Minute an, der Miner misst den Anteil je Kampagne (Start 0,85) und rechnet damit.",
    "Die Datei wird jede Minute gelesen, Änderungen gelten ohne Neustart. Speicherst du sie fehlerhaft ab, repariert der Miner sie selbst und legt die fehlerhafte Fassung als drop_campaigns.fehlerhaft.json daneben.",
]


def slugify(value):
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").replace("'", "")
    return re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")


def local_text(dt):
    if dt is None:
        return ""
    aware = dt.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        aware = aware.astimezone(ZoneInfo("Europe/Berlin"))
    except Exception:
        aware = aware.astimezone()
    return aware.strftime("%d.%m.%Y %H:%M")


def as_bool(value, default=True):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("false", "nein", "aus", "0", "no", "off"):
            return False
        if lowered in ("true", "ja", "an", "1", "yes", "on"):
            return True
    return default


def day_key():
    utc = datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        local = utc.astimezone(ZoneInfo("Europe/Berlin"))
    except Exception:
        local = utc.astimezone()
    return (utc.date(), local.date())


BADGE_TYPE = "BADGE"
LINK_FREE_TYPES = frozenset(["BADGE", "EMOTE"])
BADGE_WORD = re.compile(r"\bbadges?\b", re.IGNORECASE)
# Last resort when Twitch gave no reward type and the badge list does not know
# the campaign: a reward or campaign name that says "badge". Set to False to
# rely on Twitch's type and the badge list only.
TITLE_FALLBACK = True


def twitch_own_link(url):
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    return host == "twitch.tv" or host.endswith(".twitch.tv")


def reward_types(drop):
    types = set()
    if getattr(drop, "badge", None) is True:
        types.add(BADGE_TYPE)
    edges = getattr(drop, "benefit_edges", None)
    for edge in edges if isinstance(edges, (list, tuple)) else []:
        benefit = edge.get("benefit") if isinstance(edge, dict) else None
        if isinstance(benefit, dict) and benefit.get("distributionType"):
            types.add(str(benefit["distributionType"]).upper())
    return types


def reward_is_badge(drop):
    """True when Twitch itself marks a reward of the drop as a chat badge.

    Time based drops carry it in benefitEdges[].benefit.distributionType,
    quest rewards as the flag ``badge`` set by quests.build_quests.
    """
    if getattr(drop, "badge", None) is True:
        return True
    edges = getattr(drop, "benefit_edges", None)
    if not isinstance(edges, (list, tuple)):
        return False
    for edge in edges:
        benefit = edge.get("benefit") if isinstance(edge, dict) else None
        if isinstance(benefit, dict) and benefit.get("distributionType") == BADGE_TYPE:
            return True
    return False


class DropInfo:
    def __init__(self, drop):
        self.id = getattr(drop, "id", None)
        self.name = getattr(drop, "name", None)
        self.benefit = getattr(drop, "benefit", None)
        self.minutes_required = getattr(drop, "minutes_required", 0) or 0
        self.current_minutes_watched = getattr(drop, "current_minutes_watched", 0) or 0
        self.is_claimed = getattr(drop, "is_claimed", False) is True
        needs = getattr(drop, "needs_subscription", None)
        self.requires_subscription = bool(needs()) if callable(needs) else False
        self.has_preconditions_met = getattr(drop, "has_preconditions_met", None)
        self.start_at = getattr(drop, "start_at", None)
        self.image = getattr(drop, "item_art_url", None)
        self.badge = reward_is_badge(drop)
        self.reward_types = reward_types(drop)


class DropView:
    def __init__(self, campaign, connected=None, total=None, future=0, next_start=None):
        game = campaign.game if isinstance(campaign.game, dict) else {}
        categories = getattr(campaign, "reward_categories", None) or []
        self.quest = bool(categories)
        name = game.get("displayName") or game.get("name")
        if not name and categories:
            name = categories[0].get("displayName") or categories[0].get("name")
        self.game_name = name or "Unbekannt"
        self.game_slug = game.get("slug") or slugify(self.game_name)
        self.game_image = game.get("boxArtURL") or game.get("boxArtUrl")
        self.game_id = str(game["id"]) if game.get("id") not in (None, "") else None
        self.id = str(campaign.id)
        self.name = campaign.name
        self.display_name = campaign.name
        self.end_at = campaign.end_at
        self.start_at = campaign.start_at
        self.drops = [DropInfo(d) for d in campaign.drops]
        self.channels = [str(c) for c in (campaign.channels or [])]
        self.total_drops = total if total is not None else len(self.drops)
        self.future_drops = future
        self.next_start = next_start
        self.account_connected = connected
        self.quest_channel = False
        self.quest_slugs = []
        self.sub_hint = None
        self.channel_logins = []
        self.creator_off = False
        self.repeating = any("(repeat " in str(d.name or "") for d in self.drops)
        self.catalog_badge = False
        self.link_url = None
        self.channel_badge = None
        self.badge_stage = 0
        self.time_note = None

    def link_free(self):
        if self.quest or any(isinstance(d, quests.QuestDrop) for d in self.drops):
            return True
        if twitch_own_link(self.link_url):
            return True
        types = set()
        for drop in self.drops:
            types |= set(getattr(drop, "reward_types", None) or ())
        return bool(types) and types <= LINK_FREE_TYPES

    @property
    def is_badge(self):
        """The campaign still has a chat badge to earn (not yet claimed)."""
        return self.catalog_badge or any(d.badge for d in self.open_drops())

    @property
    def tier(self):
        """0 = global badge, 1 = normal, 2 = quest, 3 = game account not connected.

        A quest stays in its own group even when its reward is a badge.
        """
        if self.account_connected is False:
            return TIER_LAST
        if self.quest:
            return TIER_QUEST
        return TIER_BADGE if self.is_badge else TIER_NORMAL

    @property
    def daily(self):
        if self.repeating:
            return True
        if self.start_at and self.end_at:
            return (self.end_at - self.start_at) <= timedelta(hours=DAILY_HOURS)
        return False

    def open_drops(self):
        return [d for d in self.drops if not d.is_claimed]

    def open_count(self):
        return len(self.open_drops()) + self.future_drops

    def watchable(self):
        return [
            d
            for d in self.drops
            if not d.is_claimed
            and not d.requires_subscription
            and d.minutes_required > 0
            and d.has_preconditions_met is not False
        ]

    def remaining_minutes(self):
        open_drops = self.watchable()
        if not open_drops:
            return None
        return min(
            max(0, d.minutes_required - d.current_minutes_watched) for d in open_drops
        )

    def unreachable(self, now=None):
        """True when even the nearest open drop cannot be finished before the end."""
        if not self.end_at:
            return False
        left = self.remaining_minutes()
        if left is None or left <= 0:
            return False
        now = now or utc_now()
        return left > (self.end_at - now).total_seconds() / 60

    def buffer_minutes(self, now=None):
        """Minutes left until the end minus the minutes still to watch.

        None without an end or without a watchable drop, or when the campaign
        can no longer be finished (see unreachable).
        """
        if not self.end_at:
            return None
        left = self.remaining_minutes()
        if left is None:
            return None
        now = now or utc_now()
        buffer = (self.end_at - now).total_seconds() / 60 - left
        return buffer if buffer >= 0 else None

    def free_channel_badge(self):
        """A channel-bound campaign with a badge that watching earns for free."""
        return bool(self.channels) and any(d.badge for d in self.watchable())

    def free_badge_open(self):
        """A free badge is still to earn by watching (channel or global)."""
        watchable = self.watchable()
        if any(d.badge for d in watchable):
            return True
        return bool(self.catalog_badge and watchable)

    def has_progress(self):
        return any(d.current_minutes_watched > 0 for d in self.open_drops())

    def is_earnable(self):
        return self.remaining_minutes() is not None

    def only_subscription(self):
        open_drops = self.open_drops()
        return bool(open_drops) and all(d.requires_subscription for d in open_drops)

    def needs_subscription(self):
        return any(d.requires_subscription for d in self.open_drops())


TIER_BADGE, TIER_NORMAL, TIER_QUEST, TIER_LAST = 0, 1, 2, 3
# Urgency inside the normal and quest groups: a campaign whose time buffer is
# below URGENT_BUFFER_MINUTES goes first (smallest buffer first); one that still
# needs more than LONG_MINUTES goes behind the shorter ones.
URGENT_BUFFER_MINUTES = 240
LONG_MINUTES = 240
# How often a running long campaign is compared with shorter waiting ones.
RECHECK_SECONDS = 30 * 60
URGENCY_TIERS = (TIER_NORMAL, TIER_QUEST)

DEFAULT_OPTIONS = {
    "badges_first": True,
    "urgency_first": True,
    "creator_quests": True,
    "auto_within_game": True,
    "linked_only": True,
    "followed_only": False,
    "channel_badge_mode": "drops",
    "global_badge_mode": "normal",
    "pause_others": False,
    "priority_scope": "unlimited",
    "priority_until": "",
    "always_games": [],
}
DAILY_HOURS = 26
CREATOR_OFF_STATUS = "Creator-Quest ausgeschaltet"
UNREACHABLE_STATUS = "nicht mehr schaffbar (Restzeit kürzer als nötige Watchtime)"
UNLINKED_OFF_STATUS = "aus: Spielkonto nicht verbunden"
LINKS_SECONDS = 30 * 60
LINKS_RETRY_SECONDS = 2 * 60
CHANNEL_NAMES_SHOWN = 8


def empty_settings():
    return {
        "games": {},
        "campaigns": {},
        "order": [],
        "game_order": [],
        "options": dict(DEFAULT_OPTIONS),
    }


MODE_NAMES = {"normal": "normal", "drops": "vor_drops", "all": "vor_allem"}
MODE_STAGE = {"normal": 0, "drops": 1, "all": 2}


def mode_in(value, default):
    text = str(value or "").strip().lower()
    for mode, name in MODE_NAMES.items():
        if text in (mode, name):
            return mode
    return default


def read_options(data):
    raw = data.get("einstellungen") if isinstance(data, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    always = raw.get("immer_sammeln")
    return {
        "badges_first": as_bool(raw.get("abzeichen_zuerst"), True),
        "urgency_first": as_bool(raw.get("dringlichkeit_zuerst"), True),
        "creator_quests": as_bool(raw.get("creator_quests"), True),
        "auto_within_game": as_bool(raw.get("innerhalb_spiel_automatisch"), True),
        "linked_only": as_bool(raw.get("nur_verbundene_konten"), True),
        "followed_only": as_bool(raw.get("nur_gefolgte_kanaele"), False),
        "channel_badge_mode": mode_in(raw.get("kanal_abzeichen"), "drops"),
        "global_badge_mode": mode_in(raw.get("globale_abzeichen"), "normal"),
        "pause_others": as_bool(raw.get("andere_drops_pausieren"), False),
        "priority_scope": (
            "until" if str(raw.get("vorrang_gilt") or "").strip() == "bis_zum_tag" else "unlimited"
        ),
        "priority_until": str(raw.get("vorrang_bis") or "").strip(),
        "always_games": [
            str(item).strip()
            for item in (always if isinstance(always, list) else [])
            if str(item or "").strip()
        ],
    }


def write_options(options):
    return {
        "abzeichen_zuerst": bool(options.get("badges_first", True)),
        "dringlichkeit_zuerst": bool(options.get("urgency_first", True)),
        "creator_quests": bool(options.get("creator_quests", True)),
        "innerhalb_spiel_automatisch": bool(options.get("auto_within_game", True)),
        "nur_verbundene_konten": bool(options.get("linked_only", True)),
        "nur_gefolgte_kanaele": bool(options.get("followed_only", False)),
        "kanal_abzeichen": MODE_NAMES[mode_in(options.get("channel_badge_mode"), "drops")],
        "globale_abzeichen": MODE_NAMES[mode_in(options.get("global_badge_mode"), "normal")],
        "andere_drops_pausieren": bool(options.get("pause_others", False)),
        "vorrang_gilt": (
            "bis_zum_tag" if options.get("priority_scope") == "until" else "unbegrenzt"
        ),
        "vorrang_bis": str(options.get("priority_until") or "").strip(),
        "immer_sammeln": list(options.get("always_games") or []),
    }


def always_collected(view, options):
    names = (options or {}).get("always_games") or []
    texts = (
        slugify(getattr(view, "game_name", "")),
        slugify(getattr(view, "name", "")),
    )
    for name in names:
        wanted = slugify(name)
        if wanted and any(wanted == t or wanted in t for t in texts if t):
            return True
    return False


def unlinked_off(view, options):
    options = options or {}
    if not options.get("linked_only") or STATE.links is None:
        return False
    if always_collected(view, options):
        return False
    if getattr(view, "account_connected", None) is True:
        return False
    if not getattr(view, "link_url", None):
        view.link_url = STATE.link_urls.get(str(getattr(view, "id", "")))
    check = getattr(view, "link_free", None)
    return not (callable(check) and check())


def followed_off(view, options):
    options = options or {}
    return bool(options.get("followed_only")) and not always_collected(view, options)


def own_quest_channels(views, streamers):
    """Channels of the campaigns that are followed or configured: they count
    also when only followed channels are allowed."""
    own = {
        str(getattr(s, "channel_id", "") or "")
        for s in streamers or []
        if not is_drop_discovered(s)
    }
    return {
        str(channel)
        for v in views
        if v.quest_channel
        for channel in v.channels
        if str(channel) in own
    }


def acronym(name):
    words = re.findall(r"[A-Za-z]+", str(name or ""))
    letters = "".join(word[0] for word in words[:3]).upper()
    return letters if len(letters) >= 3 else None


def guess_game(campaign_name, game_names):
    text = str(campaign_name or "")
    upper = text.upper()
    for game in game_names:
        if not game or game in ("Quest", "Unbekannt"):
            continue
        if game.lower() in text.lower():
            return game
        short = acronym(game)
        if short and re.search(r"(?<![A-Z])" + re.escape(short) + r"(?![A-Z])", upper):
            return game
    return None


def urgency_key(cid, info, tier, sticky):
    """Sort key inside the tier groups when urgency is on.

    Normal and quest groups: 0 = urgent (small time buffer, smallest first),
    1 = everything else in the given order, 2 = still needs a long time (behind
    the shorter ones). The running campaign leads group 1 (it is passed as
    sticky only while no shorter one should take over, see sticky_holds).
    Other groups only keep the running campaign in front.
    """
    flag = 0 if cid == sticky else 1
    if tier not in URGENCY_TIERS:
        return (tier, 1, 0, 0, flag)
    entry = info.get(cid) or ()
    remaining = entry[2] if len(entry) > 2 else None
    buffer = entry[4] if len(entry) > 4 else None
    if buffer is not None and buffer < URGENT_BUFFER_MINUTES:
        return (tier, 0, buffer, remaining or 0, flag)
    daily = bool(entry[1]) if len(entry) > 1 else False
    if (
        remaining is not None
        and remaining > LONG_MINUTES
        and not daily
        and cid != sticky
    ):
        return (tier, 2, 0, 0, flag)
    return (tier, 1, 0, 0, flag)


def view_info(view, now=None):
    return (
        view.game_name,
        view.daily,
        view.remaining_minutes(),
        view.tier,
        view.buffer_minutes(now),
        getattr(view, "channel_badge", None),
    )


def mark_channel_badges(views, live_ids, options, now=None):
    """Flag the free badges that stand before the other drops and can still
    be finished: a badge_order.Flag in ``channel_badge``, the stage (1 before drops, 2 before streaks and points) in ``badge_stage``.
    Everything else, and every view with both stages on normal, gets None.
    """
    chosen = vorrang(options)
    now = now or utc_now()
    for view in views:
        view.channel_badge = None
        view.badge_stage = 0
        view.time_note = None
        if view.free_channel_badge():
            stage = MODE_STAGE[chosen.channel]
        elif not view.channels and view.free_badge_open():
            stage = MODE_STAGE[chosen.globals]
        else:
            stage = 0
        if not stage or view.unreachable(now):
            continue
        remaining = view.remaining_minutes()
        flag = badge_order.make_flag(
            view.id in live_ids,
            remaining if remaining is not None else 10**9,
            view.end_at,
            now,
            badge_order.CREDIT.share(view.id),
        )
        view.badge_stage = stage
        view.channel_badge = flag
        view.time_note = flag.note


def _badge_flag(info, cid):
    entry = info.get(cid)
    return entry[5] if entry and len(entry) > 5 else None


def channel_badge_order(ids, info, sticky):
    return badge_order.order(ids, lambda cid: _badge_flag(info, cid), sticky)


def measure_credit(views, now):
    """Book the minutes Twitch credits for the campaign that is watched."""
    pick = STATE.drop_pick
    view = next((v for v in views if pick and v.id == pick[1]), None)
    credited = None
    if view is not None and view.channels:
        watchable = view.watchable()
        if watchable:
            closest = min(
                watchable, key=lambda d: d.minutes_required - d.current_minutes_watched
            )
            credited = closest.current_minutes_watched
    if badge_heal.mode() == badge_heal.PAUSE:
        view = None
    badge_order.CREDIT.measure(
        view.id if view is not None and credited is not None else None, credited, now
    )


def _streak_situation(streamers, pick_login, now):
    from TwitchChannelPointsMiner.eranio import streak

    if not streak.STATE.configured:
        return False, False
    online = {
        getattr(s, "username", "")
        for s in streamers or []
        if getattr(s, "is_online", False) is True
    }
    open_tracks = [
        t
        for login, t in streak.STATE.tracks.items()
        if login in online
        and login != pick_login
        and not t.done
        and not t.gave_up
    ]
    urgent = any(
        t.expires_at is not None and t.expires_at - now <= streak.URGENT_EXPIRY_SECONDS
        for t in open_tracks
    )
    return bool(open_tracks), urgent


def heal_badge(twitch, views, streamers, now):
    pick = STATE.drop_pick
    view = next((v for v in views if pick and v.id == pick[1]), None)
    login = pick[0] if pick else None
    watching = any(
        getattr(s, "username", None) == login
        and getattr(s, "is_online", False) is True
        and getattr(s, "is_watching", False) is True
        for s in streamers or []
    )
    streaks_open, urgent = _streak_situation(streamers, login, now)

    def reopen(name):
        watchers = getattr(twitch, "stream_segment_watchers", None) or {}
        watcher = watchers.get(name)
        if watcher is not None:
            watcher.restart_session()

    badge_heal.tick(view, login, watching, now, streaks_open, urgent, reopen)
    if badge_heal.take_news():
        STATE.dirty = True
    if view is not None and getattr(view, "badge_stage", 0) in (1, 2) and view.channels:
        channel_id = next(
            (
                str(getattr(s, "channel_id", ""))
                for s in streamers or []
                if getattr(s, "username", None) == login
            ),
            None,
        )
        badge_heal.maybe_poll(twitch, view.id, channel_id, now)


def parse_day(text):
    text = str(text or "").strip()
    for pattern in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def local_today():
    from TwitchChannelPointsMiner.eranio import daily_summary

    return datetime.now(daily_summary.zone()).date()


def vorrang(options, today=None):
    """The priority settings that count right now.

    Past the day it is limited to (or with a date that is not one), the
    default values apply again.
    """
    options = options or {}
    values = SimpleNamespace(
        channel=mode_in(options.get("channel_badge_mode"), "drops"),
        globals=mode_in(options.get("global_badge_mode"), "normal"),
        pause=bool(options.get("pause_others", False)),
    )
    if options.get("priority_scope") != "until":
        return values
    text = str(options.get("priority_until") or "").strip()
    day = parse_day(text)
    if day is None:
        if text not in STATE.bad_dates:
            STATE.bad_dates.add(text)
            logger.warning(
                "Drops: 'vorrang_bis' (%s) ist kein Datum (z. B. 2027-01-05), die Standardwerte gelten",
                text or "leer",
            )
    elif (today or local_today()) <= day:
        return values
    return SimpleNamespace(channel="drops", globals="normal", pause=False)


def badge_slot_locked():
    """The running free badge is in the top stage: its channel keeps its
    place and is not lent to a streak."""
    if not STATE.configured or STATE.drop_pick is None:
        return False
    cid = STATE.drop_pick[1]
    view = next((v for v in STATE.views if v.id == cid), None)
    return view is not None and getattr(view, "badge_stage", 0) == 2


def badge_pause(view, settings, today=None):
    """True while other drops wait and this campaign has no free badge."""
    if not vorrang(settings.get("options"), today).pause:
        return False
    if view.free_badge_open():
        return False
    own = (settings.get("campaigns") or {}).get(view.id, {})
    game = (settings.get("games") or {}).get(view.game_name, {})
    return not (own.get("priority") or game.get("priority"))


def _map_groups(cid, drops_list):
    """Old entries have no group ids: match them by reward name, else minutes."""
    info = list(quests.STATE.group_info.get(cid) or [])
    used = {d["gruppe"] for d in drops_list if d.get("gruppe")}
    for d in drops_list:
        if d.get("gruppe"):
            continue
        free = [g for g in info if g["id"] not in used]
        name = str(d.get("belohnung") or d.get("name") or "")
        match = next((g for g in free if name and name in g["names"]), None)
        if match is None:
            same = [g for g in free if g["minutes"] == (d.get("minuten_noetig") or 0)]
            match = same[0] if len(same) == 1 else None
        if match is not None:
            d["gruppe"] = match["id"]
            used.add(match["id"])


def _carried_done(entry):
    """Marks an old list entry with what is known to be claimed. True when
    nothing free is left to do."""
    drops_list = [d for d in entry.get("drops") or [] if isinstance(d, dict)]
    if not drops_list or entry.get("art") != "Quest":
        return False
    cid = str(entry.get("id") or "")
    _map_groups(cid, drops_list)
    for d in drops_list:
        if d.get("gruppe") and f"{cid}#{d['gruppe']}" in quests.STATE.done_groups:
            d["abgeholt"] = True
            if d.get("minuten_noetig"):
                d["minuten_aktuell"] = d["minuten_noetig"]
    if all(d.get("abgeholt") for d in drops_list):
        entry["status"] = "alles abgeholt"
        entry["naechster_drop"] = "nichts mehr offen"
        return True
    if all(d.get("abgeholt") for d in drops_list if not d.get("abo_noetig")):
        entry["status"] = "kostenlose Belohnung abgeholt, nur Abo-Belohnung offen"
        entry["naechster_drop"] = "nur mit Abo"
        return True
    return False


class DropFile:
    def __init__(self, path=DEFAULT_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._settings = empty_settings()
        self._seen_mtime = None
        self.broken = False

    def _mtime(self):
        try:
            return os.path.getmtime(self.path)
        except OSError:
            return None

    def changed(self):
        return self._mtime() != self._seen_mtime

    def read_settings(self):
        with self._lock:
            mtime = self._mtime()
            self._seen_mtime = mtime
            if mtime is None:
                self.broken = False
                return self._settings
            try:
                with open(self.path, "r", encoding="utf-8-sig") as handle:
                    text = handle.read()
            except OSError as error:
                logger.warning(
                    "drop_campaigns.json kann nicht gelesen werden: %s", error
                )
                return self._settings
            data, fixed = self._parse(text)
            if data is not None:
                self.broken = fixed
                if fixed:
                    self._keep_broken_copy(text)
                    logger.warning(
                        "drop_campaigns.json hatte einen kleinen Fehler und wurde repariert, deine Reihenfolge bleibt."
                    )
                self._settings = self._from_data(data)
                return self._settings
            self.broken = True
            self._keep_broken_copy(text)
            salvaged = self._salvage(text)
            if salvaged is not None:
                for cid, info in salvaged["campaigns"].items():
                    previous = self._settings["campaigns"].get(cid, {})
                    info.setdefault("game", previous.get("game", ""))
                    info.setdefault("priority", previous.get("priority", False))
                    if previous.get("entry"):
                        info["entry"] = previous["entry"]
                for name, game_info in salvaged["games"].items():
                    game_info["priority"] = (
                        self._settings["games"].get(name, {}).get("priority", False)
                    )
                logger.warning(
                    "drop_campaigns.json war fehlerhaft und wurde repariert, Reihenfolge und aktiv-Werte wurden übernommen."
                )
                self._settings = salvaged
            else:
                logger.warning(
                    "drop_campaigns.json war nicht lesbar und wird mit dem letzten gültigen Stand neu geschrieben."
                )
            return self._settings

    @staticmethod
    def _from_data(data):
        games = {}
        game_order = []
        for entry in data.get("spiele") or []:
            if isinstance(entry, dict) and entry.get("spiel"):
                games[str(entry["spiel"])] = {
                    "active": as_bool(entry.get("aktiv")),
                    "slug": entry.get("slug") or None,
                    "priority": as_bool(entry.get("vorrang"), False),
                }
                if str(entry["spiel"]) not in game_order:
                    game_order.append(str(entry["spiel"]))
        campaigns = {}
        order = []
        for entry in data.get("kampagnen") or []:
            if isinstance(entry, dict) and entry.get("id"):
                cid = str(entry["id"])
                if cid in campaigns:
                    continue
                campaigns[cid] = {
                    "active": as_bool(entry.get("aktiv")),
                    "priority": as_bool(entry.get("vorrang"), False),
                    "game": str(entry.get("spiel") or ""),
                    "entry": entry,
                }
                order.append(cid)
        return {
            "games": games,
            "campaigns": campaigns,
            "order": order,
            "game_order": game_order,
            "options": read_options(data),
            "done_groups": [
                str(x) for x in (data.get("abgeholt") or []) if isinstance(x, str)
            ][-2000:],
        }

    @staticmethod
    def _parse(text):
        try:
            data = json.loads(text)
            return (data, False) if isinstance(data, dict) else (None, False)
        except ValueError:
            pass
        fixed = re.sub(r",(\s*[\]}])", r"\1", text)
        stack = []
        in_string = False
        escaped = False
        for char in fixed:
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char in "{[":
                stack.append("}" if char == "{" else "]")
            elif char in "}]" and stack and stack[-1] == char:
                stack.pop()
        if in_string:
            fixed += '"'
        fixed = fixed.rstrip().rstrip(",") + "".join(reversed(stack))
        try:
            data = json.loads(fixed)
        except ValueError:
            return None, False
        return (data, True) if isinstance(data, dict) else (None, False)

    @staticmethod
    def _salvage(text):
        flag = r'"aktiv"\s*:\s*(true|false|"[^"]*")'
        start = text.find('"kampagnen"')
        games_part = (
            text[text.find('"spiele"') : start]
            if '"spiele"' in text and start > 0
            else ""
        )
        games = {}
        for name, value in re.findall(
            r'"spiel"\s*:\s*"([^"]+)"[^{}]*?' + flag, games_part
        ):
            games[name] = {"active": as_bool(value.strip('"'))}
        part = text[start:] if start >= 0 else text
        campaigns = {}
        order = []
        previous_end = 0
        for match in re.finditer(r'"id"\s*:\s*"([^"]+)"', part):
            cid = match.group(1)
            values = re.findall(flag, part[previous_end : match.start()])
            previous_end = match.end()
            if cid in campaigns:
                continue
            campaigns[cid] = {
                "active": as_bool(values[-1].strip('"')) if values else True
            }
            order.append(cid)
        if not order and not games:
            return None
        return {
            "games": games,
            "campaigns": campaigns,
            "order": order,
            "game_order": list(games),
            "options": dict(DEFAULT_OPTIONS),
        }

    def _keep_broken_copy(self, text):
        copy_path = re.sub(r"\.json$", "", self.path) + ".fehlerhaft.json"
        try:
            with open(copy_path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            pass

    @staticmethod
    def is_active(view, settings):
        own = settings["campaigns"].get(view.id, {})
        game = settings["games"].get(view.game_name, {})
        return (
            own.get("active", True)
            and game.get("active", True)
            and not getattr(view, "creator_off", False)
            and not unlinked_off(view, settings.get("options"))
        )

    @staticmethod
    def arrange(order, info, settings):
        options = settings.get("options") or DEFAULT_OPTIONS
        result = list(order)
        sticky = settings.get("sticky")
        if options.get("auto_within_game", True):
            games = []
            for cid in order:
                game = info.get(cid, ("", False, None))[0]
                if game not in games:
                    games.append(game)
            position = {game: index for index, game in enumerate(games)}
            manual = {cid: index for index, cid in enumerate(order)}

            def key(cid):
                game, daily, remaining = info.get(cid, ("", False, None))[:3]
                return (
                    position.get(game, len(games)),
                    0 if daily else 1,
                    remaining if remaining is not None else 10**9,
                    manual[cid],
                )

            result = sorted(order, key=key)
        if options.get("badges_first", True):
            # Stable: inside a group the order stays as it was (own order or
            # the automatic one above).
            def tier(cid):
                entry = info.get(cid)
                return entry[3] if entry and len(entry) > 3 else TIER_NORMAL

            # The campaign that is running keeps its place at the front of its
            # tier, so a restart or a new badge of the same tier does not pull
            # the miner away from a drop that is half done.
            if options.get("urgency_first", True) and options.get(
                "auto_within_game", True
            ):
                result = sorted(
                    result, key=lambda cid: urgency_key(cid, info, tier(cid), sticky)
                )
            else:
                result = sorted(
                    result, key=lambda cid: (tier(cid), 0 if cid == sticky else 1)
                )
        group = [cid for cid in result if _badge_flag(info, cid) is not None]
        if group:
            chosen = set(group)
            result = channel_badge_order(group, info, sticky) + [
                cid for cid in result if cid not in chosen
            ]
        first = [cid for cid in order if DropFile.has_priority(cid, info, settings)]
        if first:
            chosen = set(first)
            result = first + [cid for cid in result if cid not in chosen]
        return result

    @staticmethod
    def has_priority(cid, info, settings):
        if (settings.get("campaigns") or {}).get(cid, {}).get("priority"):
            return True
        entry = info.get(cid)
        game = entry[0] if entry else None
        return bool((settings.get("games") or {}).get(game, {}).get("priority"))

    @staticmethod
    def _auto_key(view):
        remaining = view.remaining_minutes()
        return (
            0 if view.has_progress() else 1,
            1 if view.account_connected is False else 0,
            remaining if remaining is not None else 10**9,
            view.end_at,
        )

    @staticmethod
    def merge_order(order, items):
        by_id = {item[0]: item for item in items}
        result = [cid for cid in order if cid in by_id]
        known = set(result)
        new = [item for item in items if item[0] not in known]
        new.sort(
            key=lambda item: (item[2] is None, item[2] if item[2] is not None else 0)
        )
        for cid, game, _ in new:
            position = None
            for index, existing in enumerate(result):
                if by_id[existing][1] == game:
                    position = index + 1
            if position is None:
                result.append(cid)
            else:
                result.insert(position, cid)
            known.add(cid)
        return result

    @classmethod
    def _items(cls, views, settings):
        items = [(v.id, v.game_name, cls._auto_key(v)) for v in views]
        present = {v.id for v in views}
        for cid in settings.get("order", []):
            if cid not in present:
                items.append(
                    (cid, settings["campaigns"].get(cid, {}).get("game", ""), None)
                )
        return items

    @classmethod
    def ordered(cls, views, settings):
        by_id = {v.id: v for v in views}
        order = [
            cid
            for cid in cls.merge_order(
                settings.get("order", []), cls._items(views, settings)
            )
            if cid in by_id
        ]
        info = {v.id: view_info(v) for v in views}
        return [by_id[cid] for cid in cls.arrange(order, info, settings)]

    @classmethod
    def rank(cls, views, settings):
        return [
            v
            for v in cls.ordered(views, settings)
            if cls.is_active(v, settings)
            and v.is_earnable()
            and not v.unreachable()
            and not selfcheck.is_blocked(v.id)
            and not badge_pause(v, settings)
            and not badge_heal.deferred(v.id)
        ]

    def write(self, views, settings, statuses=None, finished=None, active=None):
        with self._lock:
            statuses = statuses or {}
            now = utc_now()
            entries = {}
            items = []
            for view in views:
                entries[view.id] = self._entry(
                    view, settings, statuses.get(view.id, "gerade kein Live-Kanal")
                )
                items.append((view.id, view.game_name, self._auto_key(view)))
            for view, status in finished or []:
                if view.id in entries:
                    continue
                entries[view.id] = self._entry(view, settings, status)
                items.append((view.id, view.game_name, None))
            for cid in settings.get("order", []):
                if cid in entries:
                    continue
                old = settings["campaigns"].get(cid, {}).get("entry")
                if not isinstance(old, dict):
                    continue
                end = self._parse_end(old.get("ende_utc"))
                if end is not None and now > end + timedelta(days=RETENTION_DAYS):
                    continue
                carried = dict(old)
                carried["aktiv"] = (
                    settings["campaigns"].get(cid, {}).get("active", True)
                )
                carried["vorrang"] = (
                    settings["campaigns"].get(cid, {}).get("priority", False)
                )
                if end is not None and now > end:
                    if carried.get("status") != "alles abgeholt":
                        carried["status"] = "abgelaufen"
                elif _carried_done(carried):
                    pass
                elif str(carried.get("status") or "").startswith(
                    ("heute erledigt", "alles abgeholt")
                ):
                    carried["status"] = DAILY_STATUS
                else:
                    carried["status"] = "gerade kein Live-Kanal"
                entries[cid] = carried
                items.append((cid, str(carried.get("spiel") or ""), None))
            order = self.merge_order(settings.get("order", []), items)
            live = {v.id: v for v in views}
            info = {
                cid: (
                    view_info(live[cid], now)
                    if cid in live
                    else (
                        entries[cid].get("spiel") or "Unbekannt",
                        False,
                        None,
                        self._entry_tier(entries[cid]),
                        None,
                    )
                )
                for cid in order
            }
            order = self.arrange(order, info, settings)
            games_seen = []
            for cid in order:
                name = entries[cid].get("spiel") or "Unbekannt"
                if name not in games_seen:
                    games_seen.append(name)
            for name in settings["games"]:
                if name not in games_seen:
                    games_seen.append(name)
            data = {
                "hinweis": HINT,
                "aktualisiert": local_text(now),
                "einstellungen": write_options(settings.get("options") or {}),
                "abgeholt": sorted(quests.STATE.done_groups)[-2000:],
                "hinweise_selbstkontrolle": selfcheck.warnings_for_file(),
                "jetzt": active,
                "konten_geprueft": (
                    local_text(datetime.utcfromtimestamp(STATE.links_checked_at))
                    if STATE.links_checked_at
                    else None
                ),
                "spiele": [
                    self._game_entry(name, settings, entries) for name in games_seen
                ],
                "kampagnen": [entries[cid] for cid in order],
            }
            tmp = f"{self.path}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
            except Exception as error:
                logger.warning(
                    "drop_campaigns.json konnte nicht geschrieben werden: %s", error
                )
                return False
            self._seen_mtime = self._mtime()
            self.broken = False
            self._settings = self._from_data(data)
            return True

    @staticmethod
    def _entry_tier(entry):
        if entry.get("konto_verbunden") == "nein":
            return TIER_LAST
        if entry.get("art") == "Quest":
            return TIER_QUEST
        return TIER_BADGE if entry.get("abzeichen") is True else TIER_NORMAL

    @staticmethod
    def _game_entry(name, settings, entries):
        info = settings["games"].get(name, {})
        slug = info.get("slug")
        if not slug:
            slug = next(
                (
                    e.get("slug")
                    for e in entries.values()
                    if e.get("spiel") == name and e.get("slug")
                ),
                None,
            )
        entry = {"spiel": name, "aktiv": info.get("active", True)}
        if info.get("priority"):
            entry["vorrang"] = True
        if slug:
            entry["slug"] = slug
        return entry

    @staticmethod
    def _parse_end(value):
        if not value:
            return None
        try:
            return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None

    def known_slugs(self):
        slugs = []
        for info in self._settings["games"].values():
            slug = info.get("slug") if isinstance(info, dict) else None
            if slug and info.get("active", True) and slug not in slugs:
                slugs.append(slug)
        return slugs

    @staticmethod
    def _entry(view, settings, status):
        own = settings["campaigns"].get(view.id, {})
        open_drops = view.open_drops()
        next_drop = "nichts mehr offen"
        candidates = view.watchable()
        if candidates:
            closest = min(
                candidates, key=lambda d: d.minutes_required - d.current_minutes_watched
            )
            label = closest.name or closest.benefit or "Drop"
            next_drop = f"{closest.current_minutes_watched} von {closest.minutes_required} Minuten ({label})"
        elif open_drops:
            next_drop = (
                "nur mit Abo"
                if view.only_subscription()
                else "nichts per Zuschauen machbar"
            )
        elif view.future_drops:
            next_drop = (
                f"ab {local_text(view.next_start)}"
                if view.next_start
                else "nächster Drop folgt"
            )
        connected = {True: "ja", False: "nein", None: "unbekannt"}[
            view.account_connected
        ]
        return {
            "spiel": view.game_name,
            "kampagne": view.display_name,
            "aktiv": own.get("active", True),
            "vorrang": own.get("priority", False),
            "status": status,
            "endet": local_text(view.end_at),
            "offen": f"{view.open_count()} von {view.total_drops} Drops",
            "naechster_drop": next_drop,
            "kanaele": _channel_text(view)
            or "alle Kanäle mit Drops für dieses Spiel",
            "abo_hinweis": view.sub_hint,
            "taeglich": view.daily,
            "creator_quest": view.quest_channel,
            "konto_verbunden": connected,
            "zeit_hinweis": view.time_note,
            "konto_link": view.link_url if view.account_connected is False else None,
            "abzeichen": view.is_badge,
            "art": "Quest" if view.quest else "Drop-Kampagne",
            "spiel_bild": view.game_image,
            "naechster_start": local_text(view.next_start) if view.next_start else None,
            "drops": [
                {
                    "name": d.name,
                    "belohnung": d.benefit,
                    "bild": d.image,
                    "minuten_noetig": d.minutes_required,
                    "minuten_aktuell": d.current_minutes_watched,
                    "abo_noetig": d.requires_subscription,
                    "abos": getattr(d, "subs_required", 0) or 0,
                    "abgeholt": d.is_claimed,
                    "gruppe": d.id,
                    "tage": getattr(d, "day_text", None),
                }
                for d in view.drops
            ],
            "abo_noetig": "ja" if view.needs_subscription() else "nein",
            "id": view.id,
            "slug": view.game_slug,
            "ende_utc": (
                view.end_at.strftime("%Y-%m-%dT%H:%M:%SZ") if view.end_at else None
            ),
        }


class Memo:
    def __init__(self, view, future, next_start):
        self.view = view
        self.future = future
        self.next_start = next_start
        self.closed = False


class State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.file = None
        self.settings = empty_settings()
        self.memo = {}
        self.views = []
        self.rank_ids = []
        self.position = {}
        self.all_ids = set()
        self.base_categories = []
        self.categories = None
        self.dirty = True
        self.last_write = 0.0
        self.last_status = 0.0
        self.day = None
        self.drop_pick = None
        self.quest_channels = set()
        self.quest_category_slugs = set()
        self.last_current = None
        self.sticky = None
        self.sticky_loaded = False
        self.sticky_checked_for = None
        self.sticky_next_check = 0.0
        self.sticky_yielded = False
        self.links = None
        self.link_urls = {}
        self.published = False
        self.links_at = None
        self.links_force = False
        self.links_checked_at = None
        self.bad_dates = set()
        self.lock = threading.RLock()


STATE = State()


def configure(path=None, categories=None):
    STATE.reset()
    channel_watch.reset()
    channel_badges.reset()
    badge_order.CREDIT.reset()
    badge_heal.reset()
    STATE.file = DropFile(path or DEFAULT_PATH)
    STATE.categories = categories
    STATE.base_categories = list(categories) if categories is not None else []
    STATE.day = day_key()
    STATE.configured = True


def active():
    return STATE.configured


def remember(campaign):
    if not STATE.configured:
        return
    try:
        now = utc_now()
        upcoming = [
            d.start_at for d in campaign.drops if d.start_at and d.start_at > now
        ]
        if campaign.start_at and campaign.start_at > now:
            upcoming.append(campaign.start_at)
        future = len([d for d in campaign.drops if d.start_at and d.start_at > now])
        view = DropView(
            campaign,
            total=len(campaign.drops),
            future=future,
            next_start=min(upcoming) if upcoming else None,
        )
        with STATE.lock:
            STATE.memo[view.id] = Memo(view, future, view.next_start)
    except Exception:
        logger.debug("Drop-Liste: Kampagne konnte nicht gemerkt werden", exc_info=True)


def fetch_links(twitch, now):
    options = (STATE.settings or {}).get("options") or {}
    forced = STATE.links_force
    if not options.get("linked_only") and not forced:
        return
    if not forced and STATE.links_at is not None and now - STATE.links_at < LINKS_SECONDS:
        return
    gql = getattr(twitch, "gql", None)
    if gql is None:
        return
    STATE.links_force = False
    STATE.links_at = now
    try:
        answer = gql.post_gql_request_raw(
            "EranioDropLinks",
            {
                "operationName": "EranioDropLinks",
                "query": (
                    "query EranioDropLinks { currentUser { dropCampaigns { id "
                    "accountLinkURL self { isAccountConnected } } } }"
                ),
                "variables": {},
            },
        )
        campaigns = (((answer or {}).get("data") or {}).get("currentUser") or {}).get(
            "dropCampaigns"
        )
    except Exception:
        campaigns = None
    if not isinstance(campaigns, list) or not campaigns:
        logger.warning(
            "Drops: Kontoverbindungen bei Twitch nicht lesbar, Filter vorerst aus"
        )
        STATE.links_at = now - LINKS_SECONDS + LINKS_RETRY_SECONDS
        return
    STATE.links_checked_at = now
    links = {}
    urls = {}
    for campaign in campaigns:
        if isinstance(campaign, dict) and campaign.get("id"):
            own = campaign.get("self") or {}
            links[str(campaign["id"])] = own.get("isAccountConnected") is True
            if campaign.get("accountLinkURL"):
                urls[str(campaign["id"])] = str(campaign["accountLinkURL"])
    STATE.link_urls = urls
    if STATE.links is None:
        logger.info(
            "Drops: Kontoverbindungen gelesen, %s von %s Kampagnen mit verbundenem Konto",
            sum(links.values()),
            len(links),
        )
    changed = [cid for cid, linked in links.items() if linked and (STATE.links or {}).get(cid) is False]
    if changed:
        logger.info("Drops: %s Kampagne(n) jetzt mit verbundenem Konto", len(changed))
    STATE.links = links
    STATE.dirty = True


def request_links_check():
    """The next published pass asks Twitch about the game accounts again."""
    STATE.links_force = True
    return True


def _link_states(twitch):
    states = {}
    try:
        for group in twitch.unlinked_drop_report() or []:
            if group.get("campaign_id"):
                states[str(group["campaign_id"])] = (
                    True if group.get("linked") else False
                )
    except Exception:
        pass
    for cid, linked in (STATE.links or {}).items():
        states[cid] = linked
    return states


def _blocked_games(twitch, now):
    blocked = set()
    health = getattr(twitch, "drop_watch_health", None) or {}
    for slug, state in health.items():
        until = (state or {}).get("blocked_until") or {}
        if any(deadline > now for deadline in until.values()):
            blocked.add(slug)
    return blocked


def _stream_ids(streamer):
    stream = getattr(streamer, "stream", None)
    ids = {str(i) for i in (getattr(stream, "campaigns_ids", None) or [])}
    ids |= {str(c.id) for c in (getattr(stream, "campaigns", None) or [])}
    return ids


def _quest_channel_ids(streamer):
    channel_id = str(getattr(streamer, "channel_id", "") or "")
    if not channel_id:
        return set()
    return {
        v.id
        for v in STATE.views
        if getattr(v, "quest_channel", False) and channel_id in v.channels
    }


def _live_ids(streamers):
    live = set()
    for streamer in streamers or []:
        if getattr(streamer, "is_online", False) is True:
            live |= _stream_ids(streamer)
            live |= _quest_channel_ids(streamer)
            live |= _quest_category_ids(streamer)
    return live


def _quest_category_ids(streamer):
    stream = getattr(streamer, "stream", None)
    game = getattr(stream, "game_name", None)
    name = game() if callable(game) else None
    slug = slugify(name or "")
    if not slug:
        return set()
    return {v.id for v in STATE.views if slug in (v.quest_slugs or [])}


def quest_stream(streamer):
    if not STATE.configured:
        return False
    if not STATE.quest_channels and not STATE.quest_category_slugs:
        return False
    if getattr(streamer, "is_online", False) is not True:
        return False
    if str(getattr(streamer, "channel_id", "") or "") in STATE.quest_channels:
        return True
    if not STATE.quest_category_slugs:
        return False
    stream = getattr(streamer, "stream", None)
    game = getattr(stream, "game_name", None)
    name = game() if callable(game) else None
    return bool(name) and slugify(name) in STATE.quest_category_slugs


def _names_match(name, game_name, other):
    name, other = str(name or "").strip(), str(other or "").strip()
    if not name or not other:
        return False
    return name.casefold() == other.casefold() or bool(
        badge_match_reason(name, game_name, other)
    )


def _catalog_badge(view, rewards, owned):
    """The badge list (drop_badge_catalog) names a still open reward of the view."""
    names = {
        str(value).strip()
        for d in view.open_drops()
        for value in (d.benefit, d.name)
        if value and str(value).strip()
    }
    if not names:
        return False
    campaign = str(view.name or "").strip().casefold()
    for reward in rewards or []:
        if not isinstance(reward, dict) or reward.get("watch_eligible") is False:
            continue
        slug = slugify(reward.get("game_slug") or reward.get("game") or "")
        same_game = bool(slug) and slug == view.game_slug
        same_campaign = bool(campaign) and (
            str(reward.get("campaign") or "").strip().casefold() == campaign
        )
        if not (same_game or same_campaign):
            continue
        badge_names = list(reward.get("badge_names") or [])
        if reward.get("reward_name"):
            badge_names.append(reward["reward_name"])
        for badge in badge_names:
            if not any(_names_match(n, view.game_name, badge) for n in names):
                continue
            if any(_names_match(badge, view.game_name, o) for o in owned or []):
                continue
            return True
    return False


def mark_badges(twitch, views):
    """Flag campaigns whose reward is a chat badge.

    Order of the sources: the reward type Twitch reports (DropInfo.badge), then
    the badge list of the miner, last the word "badge" in a reward or campaign
    name (TITLE_FALLBACK).  When Twitch names the type of every open reward and
    none is a badge, it is no badge, whatever the names say.
    """
    rewards = getattr(twitch, "drop_badge_rewards", None)
    rewards = rewards if isinstance(rewards, list) else []
    owned = getattr(twitch, "available_badge_names", None)
    owned = list(owned) if isinstance(owned, (set, list, tuple, frozenset)) else []
    for view in views:
        try:
            if view.is_badge or not view.open_drops():
                continue
            if all(getattr(d, "reward_types", None) for d in view.open_drops()):
                continue
            if _catalog_badge(view, rewards, owned):
                view.catalog_badge = True
            elif TITLE_FALLBACK and any(
                BADGE_WORD.search(str(text or ""))
                for text in [view.name]
                + [d.benefit for d in view.open_drops()]
                + [d.name for d in view.open_drops()]
            ):
                view.catalog_badge = True
        except Exception:
            logger.debug("Abzeichen-Erkennung fehlgeschlagen", exc_info=True)
    return views


def _fill_channel_logins(twitch, views):
    """Names of the allowed channels of channel-bound campaigns (from the
    channel scopes the base remembers by campaign ID)."""
    known = getattr(twitch, "known_campaign_scopes", None)
    if not isinstance(known, dict):
        return
    for view in views:
        if view.channel_logins or not view.channels:
            continue
        entry = known.get(view.id)
        try:
            logins = [str(login) for login in (entry[1] if entry else [])]
        except (TypeError, IndexError):
            continue
        view.channel_logins = logins


def channel_label(view):
    logins = [str(x) for x in view.channel_logins or [] if str(x)]
    if not logins:
        return None
    extra = len(logins) - 1
    return logins[0] + (f" +{extra}" if extra > 0 else "")


def assign_display_names(views, now=None):
    now = now or utc_now()
    groups = {}
    for view in views:
        view.display_name = view.name
        if view.end_at and now > view.end_at:
            continue
        groups.setdefault((view.game_name, view.name), []).append(view)
    for group in groups.values():
        if len(group) < 2:
            continue
        for view in group:
            label = channel_label(view) if view.channels else None
            if label:
                view.display_name = f"{view.name} ({label})"


def _channel_text(view):
    logins = list(view.channel_logins or [])
    if not logins:
        return "nur bestimmte Kanäle" if view.channels else None
    live = channel_watch.live_logins(None)
    text = "nur " + ", ".join(logins[:CHANNEL_NAMES_SHOWN])
    if len(logins) > CHANNEL_NAMES_SHOWN:
        text += f" und {len(logins) - CHANNEL_NAMES_SHOWN} weitere"
    now_live = [login for login in logins if login.lower() in live]
    if now_live:
        text += " (live: " + ", ".join(now_live[:CHANNEL_NAMES_SHOWN]) + ")"
    return text


def _build_views(twitch, campaigns):
    links = _link_states(twitch)
    views = []
    for campaign in campaigns:
        memo = STATE.memo.get(str(campaign.id))
        view = DropView(
            campaign,
            connected=links.get(str(campaign.id)),
            total=memo.view.total_drops if memo else None,
            future=memo.future if memo else 0,
            next_start=memo.next_start if memo else None,
        )
        if memo and memo.view.total_drops < len(view.drops):
            view.total_drops = len(view.drops)
        view.link_url = STATE.link_urls.get(view.id)
        if view.account_connected is False and view.link_free():
            view.account_connected = True
        views.append(view)
    known = {v.id for v in views}
    views.extend(DropView(extra) for extra in quests.extra_campaigns(known))
    views = quests.patch_views(views, STATE.settings.get("options") or DEFAULT_OPTIONS)
    for view in views:
        badge_heal.apply_fresh(view)
    _fill_channel_logins(twitch, views)
    mark_badges(twitch, views)
    names = []
    for view in views:
        if view.game_name not in names:
            names.append(view.game_name)
    for name in list((STATE.settings or {}).get("games") or {}):
        if name not in names:
            names.append(name)
    for view in views:
        if view.game_name in ("Quest", "Unbekannt"):
            found = guess_game(view.name, names)
            if found:
                view.game_name = found
                view.game_slug = slugify(found)
    assign_display_names(views)
    return views


def _status(view, live, blocked, now_utc):
    if getattr(view, "creator_off", False):
        return CREATOR_OFF_STATUS
    if unlinked_off(view, (STATE.settings or {}).get("options")):
        return UNLINKED_OFF_STATUS
    settings = STATE.settings or {}
    healing = badge_heal.status_text(view.id)
    if healing and badge_heal.deferred(view.id):
        return healing
    if badge_pause(view, settings):
        until = parse_day(settings["options"].get("priority_until"))
        when = f" bis {until.strftime('%d.%m.%Y')}" if until else ""
        return f"wartet{when} (pausiert, solange kostenlose Abzeichen Vorrang haben)"
    if selfcheck.is_blocked(view.id):
        return "pausiert (Selbstkontrolle: kein Fortschritt bei Twitch)"
    if view.end_at and now_utc > view.end_at:
        return "abgelaufen"
    if view.is_earnable() and view.unreachable(now_utc):
        return UNREACHABLE_STATUS
    if view.quest_channel and view.drops and all(d.is_claimed for d in view.drops):
        return "alles abgeholt"
    if view.quest_channel and not view.watchable() and view.only_subscription():
        if any(d.is_claimed for d in view.drops):
            return "kostenlose Belohnung abgeholt, nur Abo-Belohnung offen"
    if not view.is_earnable():
        if view.account_connected is False:
            return "Konto nicht verbunden"
        if (
            view.next_start
            and view.next_start > now_utc
            and (not view.open_drops() or getattr(view, "quest", False))
        ):
            return f"heute erledigt, nächster Drop ab {local_text(view.next_start)}"
        if view.only_subscription():
            return "nur mit Abo"
        return "nichts per Zuschauen machbar"
    if view.account_connected is False:
        return "Konto nicht verbunden"
    if view.id in live and view.game_slug in blocked:
        return "pausiert, kein Fortschritt beim Zuschauen"
    if view.id in live:
        return badge_heal.status_text(view.id) or "läuft"
    return "gerade kein Live-Kanal"


def _finished(views, now_utc):
    present = {v.id for v in views}
    result = []
    for cid, memo in list(STATE.memo.items()):
        if cid in present:
            continue
        view = memo.view
        if view.end_at and now_utc > view.end_at + timedelta(days=RETENTION_DAYS):
            del STATE.memo[cid]
            continue
        closed = DropView.__new__(DropView)
        closed.__dict__.update(view.__dict__)
        closed.drops = []
        closed.future_drops = memo.future
        closed.next_start = memo.next_start
        if view.end_at and now_utc > view.end_at:
            result.append((closed, "alles abgeholt" if memo.closed else "abgelaufen"))
            continue
        memo.closed = True
        if memo.next_start and memo.next_start > now_utc:
            result.append(
                (
                    closed,
                    f"heute erledigt, nächster Drop ab {local_text(memo.next_start)}",
                )
            )
        else:
            result.append((closed, DAILY_STATUS))
    return result


def _sync_categories(settings, ranked):
    categories = STATE.categories
    if categories is None:
        return
    known = {slugify(c) for c in STATE.base_categories}
    extra = []
    options = settings.get("options") or {}
    followed = bool(options.get("followed_only"))
    games = settings["games"]
    for name, info in games.items():
        slug = info.get("slug")
        if followed and not always_collected(
            SimpleNamespace(game_name=name, name=""), options
        ):
            continue
        if (
            slug
            and info.get("active", True)
            and slugify(slug) not in known
            and slug not in extra
        ):
            extra.append(slug)
    if followed:
        ranked = [v for v in ranked if not followed_off(v, options)]
    for view in ranked[:TOP_GAMES_SEARCHED]:
        if (
            view.game_slug
            and slugify(view.game_slug) not in known
            and view.game_slug not in extra
        ):
            extra.append(view.game_slug)
        for slug in quests.category_slugs(view):
            if slugify(slug) not in known and slug not in extra:
                extra.append(slug)
    desired = list(STATE.base_categories) + extra
    if list(categories) != desired:
        categories[:] = desired


STATUS_LINES = 10


def _log_status(ordered, finished, settings, live, blocked, statuses):
    if not ordered and not finished:
        logger.info(
            "Drops: zurzeit keine laufende Kampagne gefunden",
            extra={"emoji": ":package:"},
        )
        return
    logger.info(
        "Drops: %d Kampagnen in Arbeitsreihenfolge",
        len(ordered),
        extra={"emoji": ":package:"},
    )
    shown = 0
    hidden = 0
    for position, view in enumerate(ordered, start=1):
        state = statuses.get(view.id, "")
        if not DropFile.is_active(view, settings):
            state = "aus (aktiv: false)"
        if shown >= STATUS_LINES or not view.watchable() or state.startswith("aus"):
            hidden += 1
            continue
        shown += 1
        nxt = None
        candidates = view.watchable()
        if candidates:
            closest = min(
                candidates, key=lambda d: d.minutes_required - d.current_minutes_watched
            )
            nxt = f"{closest.current_minutes_watched}/{closest.minutes_required} Min. ({closest.name or closest.benefit or 'Drop'})"
        logger.info(
            "Drops %d. %s | %s | %d von %d offen | naechster: %s | %s",
            position,
            view.game_name,
            view.display_name,
            view.open_count(),
            view.total_drops,
            nxt or "-",
            state,
        )
    if hidden:
        logger.info(
            "Drops: %d weitere Kampagnen ohne Anzeige hier, vollständige Liste in drop_campaigns.json und auf der Drops-Seite",
            hidden,
        )
    if finished:
        logger.info("Drops: %d Kampagnen erledigt oder abgelaufen", len(finished))


def on_new_day(twitch):
    logger.info("Drops: neuer Tag, alle Kampagnen werden neu geprüft")
    health = getattr(twitch, "drop_watch_health", None)
    if isinstance(health, dict):
        for state in health.values():
            if isinstance(state, dict) and isinstance(state.get("blocked_until"), dict):
                state["blocked_until"].clear()
    for memo in STATE.memo.values():
        memo.next_start = None
    STATE.dirty = True


_REPORTED_FAILURES = set()


def first_publish_done():
    return (not STATE.configured) or STATE.published


def _report_publish_failure(error):
    tail = traceback.extract_tb(error.__traceback__)[-1:]
    where = (tail[0].filename, tail[0].lineno) if tail else None
    key = (type(error).__name__, where)
    if key in _REPORTED_FAILURES:
        logger.debug("Drop-Liste konnte nicht aktualisiert werden", exc_info=True)
        return
    _REPORTED_FAILURES.add(key)
    logger.warning(
        "Drop-Liste konnte nicht aktualisiert werden (weitere gleiche Fehler nur noch im Debug-Protokoll)",
        exc_info=True,
    )


def publish(twitch, campaigns, streamers, now=None):
    if not STATE.configured:
        return
    try:
        _publish(twitch, campaigns, streamers, time.time() if now is None else now)
    except Exception as error:
        _report_publish_failure(error)


def _update_sticky(views):
    """Remember the running campaign, after a restart from the file's "jetzt"."""
    by_id = {v.id: v for v in views}
    if STATE.drop_pick is not None:
        cid = STATE.drop_pick[1]
        if cid in by_id and by_id[cid].has_progress():
            STATE.sticky = cid
        return
    if STATE.sticky_loaded:
        if STATE.sticky not in by_id:
            STATE.sticky = None
        return
    STATE.sticky_loaded = True
    data = _read_file() or {}
    now = data.get("jetzt") if isinstance(data.get("jetzt"), dict) else {}
    name = str(now.get("kampagne") or "")
    for view in views:
        if name and name in (view.display_name, view.name) and view.has_progress():
            STATE.sticky = view.id
            break


def _shorter_waiting(view, views, settings):
    """Another campaign of the same group that is workable and needs less time."""
    mine = view.remaining_minutes()
    for other in views:
        if other.id == view.id or other.tier != view.tier:
            continue
        left = other.remaining_minutes()
        if left is None or left > LONG_MINUTES or (mine is not None and left >= mine):
            continue
        if (
            DropFile.is_active(other, settings)
            and not other.unreachable()
            and not selfcheck.is_blocked(other.id)
        ):
            return True
    return False


def sticky_holds(views, settings, now):
    """The running campaign that keeps the front of its group, or None.

    A campaign that still needs more than LONG_MINUTES gives its place up when
    shorter workable campaigns of the same group wait. This is compared when it
    starts and then every RECHECK_SECONDS, so the choice does not flip back and
    forth. An urgent campaign (small time buffer) is handled by the order
    itself, see urgency_key.
    """
    sticky = STATE.sticky
    options = settings.get("options") or {}
    if sticky is None or not (
        options.get("badges_first", True)
        and options.get("urgency_first", True)
        and options.get("auto_within_game", True)
    ):
        return sticky
    view = next((v for v in views if v.id == sticky), None)
    if view is None or view.tier not in URGENCY_TIERS:
        return sticky
    if getattr(view, "channel_badge", None) is not None:
        return sticky
    if vorrang(options).pause and view.free_badge_open():
        return sticky
    if STATE.sticky_checked_for != sticky:
        STATE.sticky_checked_for = sticky
        STATE.sticky_next_check = now + RECHECK_SECONDS
        STATE.sticky_yielded = False
    left = view.remaining_minutes()
    buffer = view.buffer_minutes()
    if left is None or left <= LONG_MINUTES or (
        buffer is not None and buffer < URGENT_BUFFER_MINUTES
    ):
        STATE.sticky_yielded = False
        return sticky
    if now >= STATE.sticky_next_check:
        STATE.sticky_next_check = now + RECHECK_SECONDS
        STATE.sticky_yielded = _shorter_waiting(view, views, settings)
        if STATE.sticky_yielded:
            logger.info(
                "Drops: %s braucht noch %d Min., kürzere Kampagnen kommen zuerst",
                view.display_name,
                left,
            )
    return None if STATE.sticky_yielded else sticky


def _current(views, streamers):
    if STATE.drop_pick is not None:
        login, cid = STATE.drop_pick
        view = next((v for v in views if v.id == cid), None)
        if view is not None:
            return {
                "kanal": login,
                "spiel": view.game_name,
                "kampagne": view.display_name,
            }
    for streamer in streamers or []:
        if getattr(streamer, "is_watching", False) is not True:
            continue
        ids = [STATE.position[i] for i in matched_ids(streamer) if i in STATE.position]
        if ids:
            view = next(v for v in views if v.id == STATE.rank_ids[min(ids)])
            return {
                "kanal": streamer.username,
                "spiel": view.game_name,
                "kampagne": view.display_name,
            }
    return None


def _archive(views):
    try:
        from TwitchChannelPointsMiner.eranio import drop_archive

        drop_archive.observe_views(views)
    except Exception:
        logger.debug("Kampagnen-Archiv nicht fortgeschrieben", exc_info=True)


def _carried_campaign_ids(now):
    ids = []
    stamp = datetime.utcfromtimestamp(now)
    for cid, own in ((STATE.settings or {}).get("campaigns") or {}).items():
        entry = own.get("entry") if isinstance(own, dict) else None
        if not isinstance(entry, dict) or entry.get("art") != "Quest":
            continue
        if entry.get("status") in ("alles abgeholt", "abgelaufen", 'kostenlose Belohnung abgeholt, nur Abo-Belohnung offen'):
            continue
        end = DropFile._parse_end(entry.get("ende_utc"))
        if end is None or end <= stamp:
            continue
        if any(d.get("tage") for d in entry.get("drops") or [] if isinstance(d, dict)):
            continue
        ids.append(str(cid))
    return ids


def _publish(twitch, campaigns, streamers, now):
    quests.refresh(twitch, now)
    quests.note_done_ids((STATE.settings or {}).get("done_groups") or [])
    channel_badges.maybe_state(
        twitch,
        channel_badges.open_campaign_ids(_carried_campaign_ids(now)),
        now,
        enabled=vorrang((STATE.settings or {}).get("options") or DEFAULT_OPTIONS).channel
        != "normal",
    )
    channel_badges.maybe_run(
        twitch,
        streamers,
        now,
        enabled=vorrang((STATE.settings or {}).get("options") or DEFAULT_OPTIONS).channel
        != "normal",
    )
    selfcheck.fetch(twitch, now)
    if STATE.file.changed():
        with STATE.lock:
            STATE.settings = STATE.file.read_settings()
            STATE.dirty = True
            STATE.links_force = True
    fetch_links(twitch, now)
    with STATE.lock:
        now_utc = utc_now()
        key = day_key()
        if key != STATE.day:
            STATE.day = key
            on_new_day(twitch)
        if STATE.file.changed():
            STATE.settings = STATE.file.read_settings()
            STATE.dirty = True
        settings = STATE.settings
        views = _build_views(twitch, list(campaigns or []))
        STATE.views = views
        mark_channel_badges(
            views, _live_ids(streamers), settings.get("options") or DEFAULT_OPTIONS
        )
        heal_badge(twitch, views, streamers, now)
        measure_credit(views, now)
        _update_sticky(views)
        settings["sticky"] = sticky_holds(views, settings, now)
        finished = _finished(views, now_utc)
        ordered = DropFile.ordered(views, settings)
        ranked = DropFile.rank(views, settings)
        STATE.views = views
        _archive(views)
        STATE.rank_ids = [v.id for v in ranked]
        STATE.position = {cid: index for index, cid in enumerate(STATE.rank_ids)}
        STATE.all_ids = {v.id for v in views}
        options = settings.get("options") or {}
        reachable = [v for v in ranked if not followed_off(v, options)]
        STATE.quest_channels = {
            channel for v in reachable if v.quest_channel for channel in v.channels
        } | own_quest_channels(ranked, streamers)
        STATE.quest_category_slugs = {
            slug for v in reachable if not v.quest_channel for slug in v.quest_slugs
        }
        quests.ensure_streamers(quests.wanted_logins(reachable))
        channel_watch.check(twitch, reachable)
        _sync_categories(settings, ranked)
        STATE.published = True
        live = _live_ids(streamers)
        blocked = _blocked_games(twitch, now)
        statuses = {v.id: _status(v, live, blocked, now_utc) for v in views}
        selfcheck.evaluate(
            views, ranked, statuses, streamers, STATE.drop_pick, slugify, now
        )
        current = _current(views, streamers)
        if current != STATE.last_current:
            STATE.dirty = True
        if STATE.dirty or now - STATE.last_write >= WRITE_INTERVAL_SECONDS:
            STATE.last_current = current
            if STATE.file.write(views, settings, statuses, finished, current):
                STATE.settings = STATE.file._settings
                STATE.dirty = False
                STATE.last_write = now
        if now - STATE.last_status >= STATUS_INTERVAL_SECONDS:
            STATE.last_status = now
            _log_status(ordered, finished, settings, live, blocked, statuses)


def matched_ids(streamer):
    ids = {i for i in _stream_ids(streamer) if i in STATE.all_ids}
    if ids:
        return ids | _quest_channel_ids(streamer)
    stream = getattr(streamer, "stream", None)
    game = (
        stream.game_name()
        if stream is not None and callable(getattr(stream, "game_name", None))
        else None
    )
    slug = slugify(game or "")
    channel_id = str(getattr(streamer, "channel_id", ""))
    return {
        v.id
        for v in STATE.views
        if (
            slug
            and v.game_slug == slug
            and not v.quest_channel
            and (not v.channels or channel_id in v.channels)
        )
        or (slug and slug in v.quest_slugs)
    } | _quest_channel_ids(streamer)


def streamer_rank(streamer):
    positions = [
        STATE.position[i] for i in matched_ids(streamer) if i in STATE.position
    ]
    return min(positions) if positions else None


def allows_watch(streamer):
    if not STATE.configured or not STATE.views or not is_drop_discovered(streamer):
        return True
    matched = matched_ids(streamer)
    if not matched:
        return True
    return any(i in STATE.position for i in matched)


def drop_wanted(streamer):
    """False when every campaign of the channel's game is off (switched off or a
    game account that is not linked while only linked ones count): the channel
    may still run for points or streak, but it holds no Drops place."""
    if not STATE.configured or not STATE.views:
        return True
    matched = matched_ids(streamer)
    if not matched:
        return not _only_unlinked_campaigns(streamer)
    return any(i in STATE.position for i in matched)


def _only_unlinked_campaigns(streamer):
    options = (STATE.settings or {}).get("options") or {}
    if not options.get("linked_only") or not STATE.links:
        return False
    campaign_ids = [str(i) for i in _stream_ids(streamer)]
    if not campaign_ids:
        return False
    if not all(STATE.links.get(i) is False for i in campaign_ids):
        return False
    if any(twitch_own_link(STATE.link_urls.get(i)) for i in campaign_ids):
        return False
    stream = getattr(streamer, "stream", None)
    name = getattr(stream, "game_name", None)
    game = name() if callable(name) else ""
    return not always_collected(
        SimpleNamespace(game_name=game or "", name=""), options
    )


def pick_key(snapshot, fallback):
    if not STATE.configured:
        return fallback

    def key(index):
        rank = streamer_rank(snapshot[index])
        return (UNRANKED if rank is None else rank, fallback(index))

    return key


def drop_rank(streamer, rank):
    if not STATE.configured:
        return rank
    position = streamer_rank(streamer)
    return (UNRANKED if position is None else position, rank)


def reserve(
    twitch, snapshot, watching, streamers_index, streams_watched, is_drop, now=None
):
    watching = list(watching)
    if not STATE.configured or not STATE.position:
        return watching
    candidates = []
    for index in streamers_index:
        if not is_drop(index):
            continue
        rank = streamer_rank(snapshot[index])
        if rank is not None:
            candidates.append((rank, index))
    if not candidates:
        STATE.drop_pick = None
        return watching
    best_rank, best = min(candidates)
    try:
        from TwitchChannelPointsMiner.eranio import drops_claimed

        drops_claimed.note_pick(
            STATE.views, STATE.rank_ids[best_rank] if 0 <= best_rank < len(STATE.rank_ids) else None
        )
    except Exception:
        pass
    if 0 <= best_rank < len(STATE.rank_ids):
        STATE.drop_pick = (snapshot[best].username, STATE.rank_ids[best_rank])
    if best in watching:
        return [i for i in watching if i == best or not is_drop(i)]
    result = [i for i in watching if not is_drop(i)]
    if result and len(result) >= streams_watched:
        for position in range(len(result) - 1, -1, -1):
            if not is_drop(result[position]):
                del result[position]
                break
        else:
            result.pop()
    return [best] + result


def _file_path():
    if STATE.file is not None:
        return STATE.file.path
    return DEFAULT_PATH


def _read_file():
    try:
        with open(_file_path(), "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


EDITOR_FIELDS = (
    "id",
    "kampagne",
    "status",
    "naechster_drop",
    "abo_hinweis",
    "taeglich",
    "creator_quest",
    "aktiv",
    "vorrang",
    "offen",
    "endet",
    "kanaele",
    "konto_verbunden",
    "zeit_hinweis",
)


def editor_view():
    with STATE.lock:
        data = _read_file()
    if data is None:
        return {"available": False}
    games = []
    by_name = {}
    active_games = {
        str(g.get("spiel")): as_bool(g.get("aktiv"))
        for g in data.get("spiele") or []
        if isinstance(g, dict) and g.get("spiel")
    }
    priority_games = {
        str(g.get("spiel")): as_bool(g.get("vorrang"), False)
        for g in data.get("spiele") or []
        if isinstance(g, dict) and g.get("spiel")
    }
    for entry in data.get("kampagnen") or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if str(entry.get("status") or "") in ("abgelaufen", "alles abgeholt"):
            continue
        name = str(entry.get("spiel") or "Unbekannt")
        if name not in by_name:
            by_name[name] = {
                "name": name,
                "active": active_games.get(name, True),
                "priority": priority_games.get(name, False),
                "campaigns": [],
            }
            games.append(by_name[name])
        by_name[name]["campaigns"].append(
            {field: entry.get(field) for field in EDITOR_FIELDS}
        )
    return {
        "available": True,
        "options": read_options(data),
        "games": games,
        "jetzt": data.get("jetzt"),
        "hinweise": data.get("hinweise_selbstkontrolle") or [],
        "aktualisiert": data.get("aktualisiert"),
    }


def apply_editor(payload):
    with STATE.lock:
        data = _read_file()
        if data is None:
            raise ValueError("drop_campaigns.json gibt es noch nicht.")
        entries = [
            e
            for e in data.get("kampagnen") or []
            if isinstance(e, dict) and e.get("id")
        ]
        wanted = [str(cid) for cid in payload.get("order") or []]
        position = {cid: index for index, cid in enumerate(wanted)}
        entries.sort(key=lambda e: position.get(str(e["id"]), len(wanted)))
        active = payload.get("active") or {}
        for entry in entries:
            if str(entry["id"]) in active:
                entry["aktiv"] = active[str(entry["id"])] is True
        priority = payload.get("priority") or {}
        for entry in entries:
            if str(entry["id"]) in priority:
                entry["vorrang"] = priority[str(entry["id"])] is True
        data["kampagnen"] = entries
        games_active = payload.get("games_active") or {}
        games_priority = payload.get("games_priority") or {}
        names = []
        for entry in entries:
            name = str(entry.get("spiel") or "Unbekannt")
            if name not in names:
                names.append(name)
        old_games = {
            str(g.get("spiel")): g
            for g in data.get("spiele") or []
            if isinstance(g, dict) and g.get("spiel")
        }
        for name in old_games:
            if name not in names:
                names.append(name)
        games = []
        for name in names:
            game = dict(old_games.get(name) or {"spiel": name, "aktiv": True})
            if name in games_active:
                game["aktiv"] = games_active[name] is True
            if name in games_priority:
                game["vorrang"] = games_priority[name] is True
            games.append(game)
        data["spiele"] = games
        options = read_options(data)
        incoming = payload.get("options") or {}
        for key in (
            "badges_first",
            "urgency_first",
            "creator_quests",
            "auto_within_game",
            "linked_only",
            "followed_only",
            "pause_others",
        ):
            if key in incoming:
                options[key] = incoming[key] is True
        for key, label in (
            ("channel_badge_mode", "Kostenlose Kanal-Abzeichen"),
            ("global_badge_mode", "Kostenlose globale Abzeichen"),
        ):
            if key in incoming:
                mode = mode_in(incoming[key], None)
                if mode is None:
                    raise ValueError(f"{label}: Auswahl nicht erlaubt.")
                options[key] = mode
        if "priority_scope" in incoming:
            scope = str(incoming["priority_scope"] or "")
            if scope not in ("unlimited", "until"):
                raise ValueError("Vorrang gilt: Auswahl nicht erlaubt.")
            options["priority_scope"] = scope
        if "priority_until" in incoming:
            options["priority_until"] = str(incoming["priority_until"] or "").strip()[:20]
        if options.get("priority_scope") == "until":
            day = parse_day(options.get("priority_until"))
            if day is None:
                raise ValueError(
                    "Vorrang gilt bis zum Tag: bitte ein Datum angeben (z. B. 05.01.2027)."
                )
            options["priority_until"] = day.strftime("%Y-%m-%d")
        else:
            options["priority_until"] = ""
        if isinstance(incoming.get("always_games"), list):
            options["always_games"] = [
                str(item).strip()
                for item in incoming["always_games"]
                if str(item or "").strip()
            ][:20]
        data["einstellungen"] = write_options(options)
        path = _file_path()
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        if STATE.configured and STATE.file is not None:
            STATE.settings = STATE.file.read_settings()
            STATE.dirty = True
            STATE.links_force = True
    logger.info("Drop-Reihenfolge auf der Einstellungsseite gespeichert.")
    return editor_view()

import json
import logging
import os
import random
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from flask import Response, abort, render_template_string, request, send_from_directory

from TwitchChannelPointsMiner import __version__
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.eranio import analytics_store, drops, follows, guest, streak
from TwitchChannelPointsMiner.utils.Utils import is_newer_version

logger = logging.getLogger(__name__)

ASSETS_DIR = Path(__file__).resolve().parents[2] / "assets" / "eranio"
IMAGE_HOST_SUFFIXES = ("jtvnw.net", "twitchcdn.net", "twitch.tv", "ttvnw.net")
UPDATE_SOURCE = (
    "https://raw.githubusercontent.com/Erani0/Twitch-Channel-Miner-Next-Gen/"
    "master/TwitchChannelPointsMiner/__init__.py"
)
UPDATE_TTL_SECONDS = 6 * 3600
UPDATE_FAILURE_TTL_SECONDS = 30 * 60
HISTORY_LIMIT = 200
STATIC_EXTENSIONS = {".css", ".js", ".png", ".ico", ".svg", ".jpg", ".jpeg", ".gif"}
VERSION_PATTERN = re.compile(r'__version__\s*=\s*"(\d+\.\d+\.\d+)"')


def safe_image(url):
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return None
    for suffix in IMAGE_HOST_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return url
    return None


def text_or_none(value, limit=300):
    if value is None:
        return None
    return str(value)[:limit]


def number_or_zero(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def json_response(payload, status=200):
    return Response(json.dumps(payload), status=status, mimetype="application/json")


def read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def campaigns_path():
    file = getattr(drops.STATE, "file", None)
    path = getattr(file, "path", None)
    return str(path) if path else drops.DEFAULT_PATH


def clean_drop(item):
    if not isinstance(item, dict):
        return None
    return {
        "name": text_or_none(item.get("name")),
        "belohnung": text_or_none(item.get("belohnung")),
        "bild": safe_image(item.get("bild")),
        "minuten_noetig": number_or_zero(item.get("minuten_noetig")),
        "minuten_aktuell": number_or_zero(item.get("minuten_aktuell")),
        "abo_noetig": item.get("abo_noetig") is True,
        "abos": number_or_zero(item.get("abos")),
        "abgeholt": item.get("abgeholt") is True,
    }


BOXART_URL = "https://static-cdn.jtvnw.net/ttv-boxart/{}-144x192.jpg"
UNKNOWN_GAMES = ("", "Unbekannt")


def game_image(game, stored=None):
    image = safe_image(stored)
    if image:
        return image
    if not isinstance(game, str) or game.strip() in UNKNOWN_GAMES:
        return None
    return BOXART_URL.format(quote(game.strip(), safe=""))


def _image_key(*parts):
    return tuple(str(p or "").strip().casefold() for p in parts)


def drop_image_index(raw_campaigns):
    index = {}
    for campaign in raw_campaigns:
        if not isinstance(campaign, dict):
            continue
        for drop in campaign.get("drops") or []:
            if not isinstance(drop, dict):
                continue
            image = safe_image(drop.get("bild"))
            if not image:
                continue
            for label in (drop.get("name"), drop.get("belohnung")):
                if not label:
                    continue
                index.setdefault(_image_key(campaign.get("kampagne"), label), image)
                index.setdefault(_image_key(campaign.get("spiel"), label), image)
    return index


def history_image(item, index):
    image = safe_image(item.get("item_art_url"))
    if image or not index:
        return image
    for scope in (item.get("campaign"), item.get("category")):
        for label in (item.get("item_name"), item.get("benefit")):
            found = index.get(_image_key(scope, label))
            if found:
                return found
    return None


def clean_campaign(item):
    if not isinstance(item, dict):
        return None
    status = text_or_none(item.get("status")) or ""
    return {
        "id": text_or_none(item.get("id")),
        "spiel": text_or_none(item.get("spiel")) or "",
        "spiel_bild": game_image(item.get("spiel"), item.get("spiel_bild")),
        "kampagne": text_or_none(item.get("kampagne")) or "",
        "aktiv": item.get("aktiv") is not False,
        "vorrang": item.get("vorrang") is True,
        "status": status,
        "endet": text_or_none(item.get("endet")),
        "ende_utc": text_or_none(item.get("ende_utc")),
        "offen": text_or_none(item.get("offen")),
        "naechster_drop": text_or_none(item.get("naechster_drop")),
        "naechster_start": text_or_none(item.get("naechster_start")),
        "art": "Quest" if item.get("art") == "Quest" else "Drop-Kampagne",
        "abo_noetig": item.get("abo_noetig") == "ja",
        "abo_hinweis": text_or_none(item.get("abo_hinweis")),
        "taeglich": item.get("taeglich") is True,
        "creator_quest": item.get("creator_quest") is True,
        "kanaele": text_or_none(item.get("kanaele")),
        "konto_verbunden": (
            item.get("konto_verbunden")
            if item.get("konto_verbunden") in ("ja", "nein", "unbekannt")
            else "unbekannt"
        ),
        "konto_link": text_or_none(item.get("konto_link")),
        "pausiert": status.startswith("pausiert"),
        "tages_drop": status.startswith("heute erledigt")
        or bool(item.get("naechster_start")),
        "drops": [d for d in (clean_drop(x) for x in item.get("drops") or []) if d],
    }


EXPIRED_STATUS = "abgelaufen"
COMPLETED_STATUS = "alles abgeholt"


def campaign_has_ended(campaign, now=None):
    if campaign["status"] in (EXPIRED_STATUS, COMPLETED_STATUS):
        return True
    end = campaign.get("ende_utc")
    if not end:
        return False
    try:
        ends_at = datetime.strptime(end, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return False
    return ends_at <= (now or datetime.now(timezone.utc))


def ended_campaign_row(campaign):
    drops_list = campaign["drops"]
    return {
        "spiel": campaign["spiel"],
        "spiel_bild": campaign["spiel_bild"],
        "kampagne": campaign["kampagne"],
        "endet": campaign["endet"],
        "ende_utc": campaign["ende_utc"],
        "abgeschlossen": campaign["status"] == COMPLETED_STATUS,
        "drops_gesamt": len(drops_list),
        "drops_abgeholt": sum(1 for d in drops_list if d["abgeholt"]),
    }


def drops_overview():
    data = read_json_file(campaigns_path())
    campaigns = []
    ended = []
    current = None
    updated = None
    checked = None
    images = {}
    hints = []
    if isinstance(data, dict):
        hints = [
            text
            for text in (
                text_or_none(item, 300)
                for item in data.get("hinweise_selbstkontrolle") or []
            )
            if text
        ]
        images = drop_image_index(data.get("kampagnen") or [])
        priority_games = {
            str(g.get("spiel"))
            for g in data.get("spiele") or []
            if isinstance(g, dict) and g.get("spiel") and g.get("vorrang") is True
        }
        for item in data.get("kampagnen") or []:
            campaign = clean_campaign(item)
            if campaign is None:
                continue
            if campaign["spiel"] in priority_games:
                campaign["vorrang"] = True
            if campaign_has_ended(campaign):
                ended.append(ended_campaign_row(campaign))
            else:
                campaigns.append(campaign)
        ended.sort(key=lambda r: r["ende_utc"] or "", reverse=True)
        updated = text_or_none(data.get("aktualisiert"))
        checked = text_or_none(data.get("konten_geprueft"))
        raw_current = data.get("jetzt")
        if isinstance(raw_current, dict):
            current = {
                "kanal": text_or_none(raw_current.get("kanal")),
                "spiel": text_or_none(raw_current.get("spiel")),
                "kampagne": text_or_none(raw_current.get("kampagne")),
            }
    history = drop_history(images)
    history["kampagnen"] = ended
    history = remember_history(history)
    return {
        "kampagnen": campaigns,
        "jetzt": current,
        "aktualisiert": updated,
        "konten_geprueft": checked,
        "hinweise": hints,
        "verlauf": history,
    }


HISTORY_FILE = "drop_history_eranio.json"
HISTORY_KEEP = 2000
HISTORY_KINDS = ("abgeholt", "abgelaufen", "kampagnen")
HISTORY_LOCK = threading.Lock()


def history_key(kind, row):
    if kind == "kampagnen":
        parts = (row.get("id"), row.get("spiel"), row.get("kampagne"))
        if not row.get("id"):
            parts = (None, row.get("spiel"), row.get("kampagne"), row.get("ende_utc"))
    else:
        parts = (
            row.get("drop_id"),
            row.get("campaign"),
            row.get("item_name"),
            row.get("benefit"),
        )
        if not row.get("drop_id"):
            parts = (row.get("category"),) + parts[1:]
    return kind + ":" + "|".join(str(p or "").casefold() for p in parts)


def history_sort_value(kind, row):
    if kind == "kampagnen":
        return row.get("ende_utc") or ""
    return row.get("datetime") or ""


def remember_history(current):
    analytics_path = getattr(Settings, "analytics_path", None)
    if not analytics_path:
        return {k: list(current.get(k) or [])[:HISTORY_LIMIT] for k in HISTORY_KINDS}
    path = os.path.join(analytics_path, HISTORY_FILE)
    with HISTORY_LOCK:
        stored = analytics_store.read_doc("drop_history", path, None)
        entries = stored.get("eintraege") if isinstance(stored, dict) else None
        known = {}
        changed = False
        for entry in entries if isinstance(entries, list) else []:
            if (
                isinstance(entry, dict)
                and entry.get("art") in HISTORY_KINDS
                and isinstance(entry.get("daten"), dict)
                and isinstance(entry.get("key"), str)
            ):
                key = history_key(entry["art"], entry["daten"])
                if key != entry["key"]:
                    entry = dict(entry, key=key)
                    changed = True
                earlier = known.get(key)
                if earlier is not None:
                    changed = True
                    if history_sort_value(
                        entry["art"], entry["daten"]
                    ) >= history_sort_value(earlier["art"], earlier["daten"]):
                        continue
                known[key] = entry
        for kind in HISTORY_KINDS:
            image_field = "spiel_bild" if kind == "kampagnen" else "item_art_url"
            for row in current.get(kind) or []:
                key = history_key(kind, row)
                entry = known.get(key)
                if entry is None:
                    known[key] = {"key": key, "art": kind, "daten": dict(row)}
                    changed = True
                elif not entry["daten"].get(image_field) and row.get(image_field):
                    entry["daten"][image_field] = row[image_field]
                    changed = True
        ordered = sorted(
            known.values(),
            key=lambda e: history_sort_value(e["art"], e["daten"]),
            reverse=True,
        )
        if len(ordered) > HISTORY_KEEP:
            ordered = ordered[:HISTORY_KEEP]
            changed = True
        if changed:
            try:
                analytics_store.write_doc(
                    "drop_history", path, {"version": 1, "eintraege": ordered}
                )
            except OSError:
                logger.warning("Der Drop-Verlauf konnte nicht gespeichert werden.")
    result = {kind: [] for kind in HISTORY_KINDS}
    for entry in ordered:
        if len(result[entry["art"]]) < HISTORY_LIMIT:
            result[entry["art"]].append(entry["daten"])
    return result


def drop_history(images=None):
    analytics_path = getattr(Settings, "analytics_path", None)
    if not analytics_path:
        return {"abgeholt": [], "abgelaufen": []}
    data = read_json_file(os.path.join(analytics_path, "drops_by_category.json"))
    entries = data.get("drops") if isinstance(data, dict) else None
    claimed = []
    expired = []
    for item in entries if isinstance(entries, list) else []:
        if not isinstance(item, dict):
            continue
        row = {
            "x": number_or_zero(item.get("x")),
            "datetime": text_or_none(item.get("datetime")),
            "category": text_or_none(item.get("category")) or "",
            "campaign": text_or_none(item.get("campaign")),
            "item_name": text_or_none(item.get("item_name")),
            "benefit": text_or_none(item.get("benefit")),
            "streamer": text_or_none(item.get("streamer")),
            "minutes_required": number_or_zero(item.get("minutes_required")),
            "current_minutes_watched": number_or_zero(
                item.get("current_minutes_watched")
            ),
            "item_art_url": history_image(item, images),
        }
        if item.get("status") == "captured":
            claimed.append(row)
        elif item.get("status") == "failed" or item.get("failed_to_achieve") is True:
            expired.append(row)
    claimed.sort(key=lambda r: r["x"], reverse=True)
    expired.sort(key=lambda r: r["x"], reverse=True)
    return {"abgeholt": claimed[:HISTORY_LIMIT], "abgelaufen": expired[:HISTORY_LIMIT]}


def streak_days_of(login):
    track = streak.STATE.tracks.get(login)
    if track is not None and track.value is not None:
        return track.value
    return streak.STATE.known_length.get(login)


def now_watching_overview():
    analytics_path = getattr(Settings, "analytics_path", None)
    entries = []
    if analytics_path:
        data = read_json_file(os.path.join(analytics_path, "now_watching.json"))
        if isinstance(data, list):
            entries = [e for e in data if isinstance(e, dict)]
    drop_channels = set()
    pick = drops.STATE.drop_pick
    if pick:
        drop_channels.add(str(pick[0]).lower())
    campaigns = read_json_file(campaigns_path())
    if isinstance(campaigns, dict) and isinstance(campaigns.get("jetzt"), dict):
        channel = text_or_none(campaigns["jetzt"].get("kanal"), 60)
        if channel:
            drop_channels.add(channel.lower())
    result = []
    for entry in entries:
        login = text_or_none(entry.get("username"), 60)
        if not login:
            continue
        reasons = []
        if entry.get("reason") == "drops" or login.lower() in drop_channels:
            reasons.append("Drop")
        elif entry.get("reason") == "badge":
            reasons.append("Badge")
        track = streak.STATE.tracks.get(login)
        if track is not None and not track.done and not track.gave_up:
            reasons.append("Streak")
        if not reasons:
            reasons.append("Points")
        result.append(
            {
                "username": login,
                "reasons": reasons,
                "game": text_or_none(entry.get("game")),
                "channel_points": number_or_zero(entry.get("channel_points")),
                "streak_days": streak_days_of(login),
            }
        )
    info = streak.loan_info()
    return {
        "channels": result,
        "streak_loan": {
            "active": info.active,
            "login": info.login,
            "expires_at": info.expires_at,
        },
    }


def last_streak_days(analytics_file):
    data = read_json_file(analytics_file)
    series = data.get("streak") if isinstance(data, dict) else None
    if isinstance(series, list) and series and isinstance(series[-1], dict):
        value = series[-1].get("y")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


class UpdateInfo:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.latest = None
        self.checked_at = None
        self.failed = False


UPDATE = UpdateInfo()


def fetch_latest_version():
    response = requests.get(UPDATE_SOURCE, timeout=(5, 10))
    response.raise_for_status()
    found = VERSION_PATTERN.search(response.text)
    return found.group(1) if found else None


def update_info(now=None):
    """The newest published version.  The lock is held only to decide and to
    store: the request itself runs outside, so other visitors get the last
    known answer instead of waiting for GitHub."""

    now = time.time() if now is None else now
    with UPDATE.lock:
        ttl = UPDATE_FAILURE_TTL_SECONDS if UPDATE.failed else UPDATE_TTL_SECONDS
        due = UPDATE.checked_at is None or now - UPDATE.checked_at >= ttl
        if due:
            # Marked now, so a second visitor does not ask again meanwhile.
            UPDATE.checked_at = now
    if due:
        try:
            fetched = fetch_latest_version()
        except Exception:
            fetched = None
        with UPDATE.lock:
            UPDATE.latest = fetched
            UPDATE.failed = fetched is None
    with UPDATE.lock:
        latest = UPDATE.latest
    available = latest is not None and is_newer_version(latest, __version__)
    return {"available": available, "latest": latest if available else None}


_OPTIONS_CACHE = {"stamp": None, "value": {}}
_OPTION_ENV = {
    "show_logs": "ERANIO_SHOW_LOGS",
    "hide_drops_for_guests": "ERANIO_HIDE_DROPS_FOR_GUESTS",
}


def _config_value(name):
    """The raw entry of ``ERANIO_CONFIG``, read again when the file changes."""

    from TwitchChannelPointsMiner.eranio import config_file

    try:
        path = config_file.config_path()
        stamp = (str(path), os.path.getmtime(path))
    except OSError:
        return None
    if _OPTIONS_CACHE["stamp"] != stamp:
        try:
            value = config_file.runtime_eranio_options()
        except Exception:
            value = {}
        _OPTIONS_CACHE.update(stamp=stamp, value=value)
    return _OPTIONS_CACHE["value"].get(name)


def option(name, default):
    """A dashboard switch of ``ERANIO_CONFIG`` (settings page); the
    environment variable of the switch wins."""

    env = os.environ.get(_OPTION_ENV.get(name, "ERANIO_" + name.upper()))
    if env is not None and env != "":
        return env.strip().lower() in ("1", "true", "yes", "on")
    found = _config_value(name)
    return found if isinstance(found, bool) else default


def text_option(name):
    found = _config_value(name)
    return found if isinstance(found, str) else None


def choice_option(name, default, allowed):
    env = os.environ.get("ERANIO_" + name.upper())
    found = env if env else _config_value(name)
    return found if found in allowed else default


def int_option(name, default, low, high):
    env = os.environ.get("ERANIO_" + name.upper())
    found = int(env) if env and env.lstrip("-").isdigit() else _config_value(name)
    if isinstance(found, bool) or not isinstance(found, int) or not low <= found <= high:
        return default
    return found


def logs_enabled():
    """Logs are shown and served only with ``show_logs`` (default off)."""

    return option("show_logs", False)


def design_dark():
    """The design of the dashboard and the settings page (setting ``design``,
    default dark), the same for every visitor."""

    return choice_option("design", "dark", ("dark", "light")) == "dark"


def mark_chart_state(payload, last_x=None):
    """Adds ``state`` to chart data: ``empty`` (no data at all), ``stale``
    (only the last known state, nothing inside the range, ``last_x`` is the
    time of it) or ``ok``."""

    series = payload.get("series") if isinstance(payload, dict) else None
    if not series:
        payload["state"] = "empty"
    elif all(isinstance(e, dict) and e.get("z") == "No Stream" for e in series):
        payload["state"] = "stale"
        if last_x is not None:
            payload["last_x"] = last_x
    else:
        payload["state"] = "ok"
    return payload


def hide_drops_for_guests():
    return option("hide_drops_for_guests", True)


GUEST_COOKIE = "miner_guest"
GUEST_SELECTION_SECONDS = 3600
GUEST_SELECTION_MAX = 500
GUEST_SELECTIONS = {}
GUEST_LOCK = threading.Lock()


def guest_view():
    """What a guest may see (settings page, area Gastansicht).  Defaults:
    whole channel list, no point numbers, last 24 hours, no streaks."""

    legacy_off = os.environ.get("ERANIO_HIDE_CHANNELS_FOR_GUESTS", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    listing = choice_option("guest_channel_list", "full", ("off", "selection", "full"))
    unit = choice_option("guest_range_unit", "hours", ("hours", "days"))
    amount = int_option("guest_range_value", 24, 1, 3650)
    return {
        "list": "off" if legacy_off else listing,
        "count": int_option("guest_channel_count", 10, 1, 1000),
        "random": option("guest_channel_random", True),
        "points": option("guest_show_points", False),
        "streaks": option("guest_show_streaks", False),
        "range_ms": amount * (3600_000 if unit == "hours" else 86_400_000),
    }


def hide_channels_for_guests():
    return guest_view()["list"] == "off"


def _login_of(name):
    return str(name).removesuffix(".json").lower()


def _guest_selection(rows, new=False):
    """``(id, logins, created)`` of the guest's current selection; a new
    visit of the page (``new``) or a missing/expired id draws a new one."""

    now = time.time()
    view = guest_view()
    with GUEST_LOCK:
        for key in [k for k, v in GUEST_SELECTIONS.items() if v[0] < now]:
            del GUEST_SELECTIONS[key]
        key = request.cookies.get(GUEST_COOKIE)
        if not new and key in GUEST_SELECTIONS:
            return key, GUEST_SELECTIONS[key][1], False
        logins = sorted({_login_of(row["name"]) for row in rows})
        if len(logins) > view["count"]:
            if view["random"]:
                logins = sorted(random.sample(logins, view["count"]))
            else:
                logins = logins[: view["count"]]
        if len(GUEST_SELECTIONS) >= GUEST_SELECTION_MAX:
            oldest = min(GUEST_SELECTIONS, key=lambda k: GUEST_SELECTIONS[k][0])
            del GUEST_SELECTIONS[oldest]
        key = secrets.token_urlsafe(12)
        GUEST_SELECTIONS[key] = (now + GUEST_SELECTION_SECONDS, logins)
        return key, logins, True


def _set_guest_cookie(response, key):
    response.set_cookie(
        GUEST_COOKIE,
        key,
        max_age=GUEST_SELECTION_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=guest.secure_request(),
        path="/",
    )
    return response


def restrict_for_guest(data):
    """Chart data for a guest: only the allowed time range, no annotations,
    no streaks and no real point numbers unless the owner allows them."""

    view = guest_view()
    if not isinstance(data, dict):
        return mark_chart_state({"series": [], "streak": [], "annotations": []})
    start = time.time() * 1000 - view["range_ms"]

    def inside(entries):
        return [
            dict(entry)
            for entry in entries or []
            if isinstance(entry, dict)
            and isinstance(entry.get("x"), (int, float))
            and entry["x"] >= start
        ]

    series = inside(data.get("series"))
    stale_x = None
    if not series:
        before = [
            e
            for e in data.get("series") or []
            if isinstance(e, dict)
            and isinstance(e.get("x"), (int, float))
            and isinstance(e.get("y"), (int, float))
            and e["x"] < start
        ]
        if before:
            last = max(before, key=lambda e: (e["x"], e["y"]))
            stale_x = last["x"]
            series = [
                {"x": int(start), "y": last["y"], "z": "No Stream"},
                {"x": int(time.time() * 1000), "y": last["y"], "z": "No Stream"},
            ]
    streak = inside(data.get("streak")) if view["streaks"] else []
    if not view["points"]:
        values = [e["y"] for e in series if isinstance(e.get("y"), (int, float))]
        low, high = (min(values), max(values)) if values else (0, 0)
        for entry in series:
            y = entry.get("y")
            if isinstance(y, (int, float)) and high > low:
                entry["y"] = round((y - low) / (high - low) * 100, 1)
            else:
                entry["y"] = 0
    return mark_chart_state(
        {"series": series, "streak": streak, "annotations": []}, stale_x
    )


def restrict_rows_for_guest(rows):
    view = guest_view()
    out = []
    for row in rows:
        row = dict(row)
        if not view["points"]:
            row.pop("points", None)
        if not view["streaks"]:
            row.pop("watch_streak_days", None)
        out.append(row)
    return out


# Everything a visitor without a session may reach.  Anything not listed here
# (also every route added later) is refused for a guest.
GUEST_GET_PATHS = frozenset(
    {
        "/",
        "/session",
        "/import_status",
        "/streamers",
        "/drops",
        "/settings",
        "/settings/api/session",
    }
)
# The only writing routes: the two sign-ins (their own password checks).
GUEST_POST_PATHS = frozenset({"/login", "/settings/api/login", "/settings/api/logout"})
GUEST_STATIC_PREFIXES = ("/static/", "/assets/")
GUEST_HEALTH_PATH = "/health"
GUEST_JSON_PREFIX = "/json/"


def guest_policy(path, method):
    """What a visitor without a session may get.  Returns a 403 response, or
    None when the request may pass (the views filter their data themselves).

    Allow list: with a password set, a visitor without a valid session gets
    only the routes named below.  Everything else is refused, also routes
    that are added later.  Writing methods are refused except the sign-ins.

    | route | guest |
    | GET /, static files, /session, /import_status, /settings (login page), /settings/api/session | allowed (the page hides the sections) |
    | POST /login, POST /settings/api/login | allowed (password check) |
    | /logout | allowed for a guest, too (clears the cookie only) |
    | /drops | 403 with hide_drops_for_guests |
    | /streamers (list) | per guest_channel_list (off: empty, selection, full), no former channels |
    | /json/<name> | 403 with list off or a channel outside the guest's selection; range, points, streaks per guest view |
    | everything else (history, /json_all, /log, /watching, /now_watching, /daily_summary, /update_info, /drops_by_category, /miner-instance, /dashboard_prefs, /config*, the rest of /settings) | 403 |
    """

    if not guest.is_guest():
        return None
    path = path.rstrip("/") or "/"
    method = (method or "GET").upper()
    refused = json_response({"error": "Please sign in."}, 403)
    if method not in ("GET", "HEAD"):
        if method == "POST" and (path in GUEST_POST_PATHS or path == "/logout"):
            return None
        return refused
    if path in GUEST_GET_PATHS:
        if path == "/drops" and hide_drops_for_guests():
            return refused
        return None
    if path.startswith(GUEST_STATIC_PREFIXES):
        return None
    if path == GUEST_HEALTH_PATH or path.startswith(GUEST_HEALTH_PATH + "/"):
        # The health endpoint checks its own token and answers 404 otherwise.
        return None
    if path.startswith(GUEST_JSON_PREFIX):
        mode = guest_view()["list"]
        if mode == "off":
            return refused
        if mode == "selection":
            key = request.cookies.get(GUEST_COOKIE)
            with GUEST_LOCK:
                entry = GUEST_SELECTIONS.get(key)
            if (
                entry is None
                or entry[0] < time.time()
                or _login_of(path[len(GUEST_JSON_PREFIX) :]) not in entry[1]
            ):
                return refused
        return None
    return refused


def window_ms(start_date, end_date):
    """The chart window of a request in milliseconds, for the database query.
    Mirrors ``filter_datas``; a bad date means no window (it raises there)."""

    try:
        start = (
            datetime.strptime(start_date, "%Y-%m-%d").timestamp() * 1000
            if start_date is not None
            else None
        )
        end = (
            (datetime.strptime(end_date, "%Y-%m-%d") if end_date is not None else datetime.now())
            .replace(hour=23, minute=59, second=59)
            .timestamp()
            * 1000
        )
    except ValueError:
        return None, None
    return (None if start is None else int(start)), int(end)


def install(app, server):
    from TwitchChannelPointsMiner.classes import AnalyticsServer as base

    template_path = ASSETS_DIR / "index.html"

    def asset_version():
        newest = 0
        for name in ("dashboard.js", "dashboard.css", "dark-theme.css", "light-theme.css"):
            try:
                newest = max(newest, os.path.getmtime(ASSETS_DIR / name))
            except OSError:
                pass
        return int(newest)

    def index(refresh=5, days_ago=7, log_poll_interval=5, miner_instance=None):
        source = template_path.read_text(encoding="utf-8")
        view = guest_view()
        is_guest = guest.is_guest()
        selection = None
        if is_guest and view["list"] == "selection":
            selection = _guest_selection(json.loads(rows_payload(False)), new=True)[0]
        page = render_template_string(
            source,
            refresh=refresh * 60 * 1000,
            daysAgo=days_ago,
            logPollInterval=log_poll_interval * 1000,
            server_name=os.environ.get("SERVER_NAME", "Twitch Channel Miner Next Gen"),
            asset_version=asset_version(),
            settings_enabled=getattr(server, "eranio_settings_enabled", False),
            version_label=analytics_store.version_label(),
            show_logs=logs_enabled() and not guest.is_guest(),
            guest_mode=guest.STATE.enabled,
            guest=guest.is_guest(),
            hide_drops=guest.is_guest() and hide_drops_for_guests(),
            show_overview=not is_guest,
            hide_channels=is_guest and view["list"] == "off",
            dark=design_dark(),
            guest_view={
                "guest": is_guest,
                "points": (not is_guest) or view["points"],
                "streaks": (not is_guest) or view["streaks"],
                "hours": round(view["range_ms"] / 3600_000, 2),
            },
        )
        response = Response(page, mimetype="text/html")
        if selection:
            _set_guest_cookie(response, selection)
        return response

    def rows_payload(show_former):
        cache_key = "streamers_eranio_former" if show_former else "streamers_eranio"
        cached = base.response_cache.get(cache_key)
        if cached is not None:
            return cached
        if analytics_store.reads_db():
            payload = json.dumps(analytics_store.visible_rows(show_former))
        else:
            rows = []
            for name in sorted(base.streamers_available()):
                summary = base.get_streamer_summary(name)
                rows.append(
                    {
                        "name": name,
                        **summary,
                        "watch_streak_days": last_streak_days(
                            os.path.join(Settings.analytics_path, name)
                        ),
                    }
                )
            payload = json.dumps(rows)
        base.response_cache.set(cache_key, payload)
        return payload

    def streamers():
        if not guest.is_guest():
            return Response(
                rows_payload(request.args.get("former") == "1"),
                status=200,
                mimetype="application/json",
            )
        mode = guest_view()["list"]
        if mode == "off":
            return json_response([])
        rows = json.loads(rows_payload(False))
        key = None
        if mode == "selection":
            key, logins, created = _guest_selection(rows)
            rows = [row for row in rows if _login_of(row["name"]) in logins]
            if not created:
                key = None
        response = json_response(restrict_rows_for_guest(rows))
        return _set_guest_cookie(response, key) if key else response

    def channel_name(streamer):
        return str(streamer).removesuffix(".json").lower()

    def json_view(streamer):
        if guest.is_guest():
            if analytics_store.reads_db():
                now = int(time.time() * 1000)
                data = analytics_store.read_channel(
                    channel_name(streamer), now - guest_view()["range_ms"], now + 86_400_000
                )
                if data is None:
                    return json_response({"error": f"File '{streamer}' not found."}, 404)
            else:
                original = base.read_json(streamer)
                if original.status_code != 200:
                    return original
                data = json.loads(original.get_data(as_text=True))
            return json_response(restrict_for_guest(data))
        if not analytics_store.reads_db():
            original = base.read_json(streamer)
            if original.status_code != 200:
                return original
            return json_response(
                mark_chart_state(json.loads(original.get_data(as_text=True)))
            )
        start_date = request.args.get("startDate", type=str)
        end_date = request.args.get("endDate", type=str)
        data = analytics_store.read_channel(
            channel_name(streamer), *window_ms(start_date, end_date)
        )
        if data is None:
            message = f"File '{streamer}' not found."
            logger.error(message)
            return json_response({"error": message}, 404)
        known = [
            e["x"]
            for e in data.get("series") or []
            if isinstance(e, dict) and isinstance(e.get("x"), (int, float))
        ]
        return json_response(
            mark_chart_state(
                base.filter_datas(start_date, end_date, data),
                max(known) if known else None,
            )
        )

    def json_all_view():
        if not analytics_store.reads_db():
            return base.json_all()
        cached = base.response_cache.get("json_all")
        if cached is not None:
            return Response(cached, status=200, mimetype="application/json")
        payload = json.dumps(
            [
                {
                    "name": row["name"].removesuffix(".json"),
                    "data": base.filter_datas(
                        None,
                        None,
                        analytics_store.read_channel(row["name"].removesuffix(".json"))
                        or {},
                    ),
                }
                for row in analytics_store.visible_rows()
            ]
        )
        base.response_cache.set("json_all", payload)
        return Response(payload, status=200, mimetype="application/json")

    def static(filename):
        if os.path.splitext(filename)[1].lower() not in STATIC_EXTENSIONS:
            abort(404)
        return send_from_directory(ASSETS_DIR, filename, max_age=0)

    def not_available(*args, **kwargs):
        abort(404)

    def guard():
        if request.path.startswith("/config"):
            abort(404)
        if request.path.rstrip("/") == "/log" and (
            not logs_enabled() or guest.is_guest()
        ):
            return json_response({"error": "Logs are not shown in the dashboard."}, 403)
        denied = guest_policy(request.path, request.method)
        if denied is not None:
            return denied
        if (
            server.host in base.LOOPBACK_HOSTS
            and base._request_hostname(request.host)
            not in base.LOOPBACK_HOSTS | getattr(server, "allowed_hosts", frozenset())
        ):
            return json_response({"error": "Unrecognized Host header."}, 403)
        return None

    def drops_view():
        return json_response(drops_overview())

    def watching_view():
        return json_response(now_watching_overview())

    def daily_view():
        # The numbers exist only for the signed in owner: checked here again
        # in case the route guard is ever changed.
        if guest.is_guest():
            return json_response({"error": "Please sign in."}, 403)
        from TwitchChannelPointsMiner.eranio import daily_summary

        streaks = {
            login: track.value
            for login, track in streak.STATE.tracks.items()
            if track.value is not None and not track.gave_up
        }
        period = request.args.get("period", "day")
        return json_response(daily_summary.summary(period=period, current_streaks=streaks))

    def update_view():
        return json_response(update_info())

    def import_view():
        return json_response(analytics_store.import_status())

    app.add_url_rule("/import_status", "eranio_import_status", import_view, methods=["GET"])
    functions = app.view_functions
    functions["streamers"] = streamers
    functions["json"] = json_view
    functions["json_all"] = json_all_view
    functions["delete_streamer_analytics"] = not_available
    functions["static"] = static
    functions["web_config"] = not_available
    functions["test_web_notification"] = not_available
    functions["index"] = index
    app.before_request_funcs.setdefault(None, []).insert(0, guard)
    app.add_url_rule("/drops", "eranio_drops", drops_view, methods=["GET"])
    app.add_url_rule("/watching", "eranio_watching", watching_view, methods=["GET"])
    app.add_url_rule("/update_info", "eranio_update", update_view, methods=["GET"])
    app.add_url_rule("/daily_summary", "eranio_daily_summary", daily_view, methods=["GET"])

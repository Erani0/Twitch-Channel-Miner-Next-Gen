"""Day figures for the daily overview.

Points are counted where the miner books them (``Streamer.update_history``,
wrapped in ``watchdog.install``), per day and kind.  The numbers live in the
statistics database (document ``daily_points``, file in ``json`` mode).

Shown in two places, both only for the signed in owner: the dashboard card
(``/daily_summary``, 403 for guests) and a Gotify message once a day.
"""

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from TwitchChannelPointsMiner.eranio import analytics_store

logger = logging.getLogger(__name__)

DOC_NAME = "daily_points"
FILE_NAME = "daily_points_eranio.json"
KEEP_DAYS = 45
DEFAULT_ZONE = "Europe/Berlin"
DEFAULT_TIME = "08:00"
KINDS = ("watch", "claim", "streak", "raid", "other")
REASON_KIND = {"WATCH": "watch", "CLAIM": "claim", "WATCH_STREAK": "streak", "RAID": "raid"}
LABELS = {
    "watch": "Zuschauen",
    "claim": "Bonus",
    "streak": "Watch-Streak",
    "raid": "Raid",
    "other": "Sonstiges",
}
EVENT_KEYS = ("rescued", "broken", "failed", "lost")


class DailyState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.days = {}
        self.sent_day = None
        self.sent_week = None
        self.loaded = False
        self.dirty = False
        self.saved_at = 0.0


STATE = DailyState()


# -- time ----------------------------------------------------------------------
def zone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(DEFAULT_ZONE)
    except Exception:
        return datetime.now().astimezone().tzinfo or timezone.utc


def day_of(timestamp, tz=None):
    return datetime.fromtimestamp(timestamp, tz or zone()).strftime("%Y-%m-%d")


def shift_day(day, delta):
    value = datetime.strptime(day, "%Y-%m-%d") + timedelta(days=delta)
    return value.strftime("%Y-%m-%d")


def valid_time(text):
    try:
        hour, minute = str(text).split(":")
        return 0 <= int(hour) <= 23 and 0 <= int(minute) <= 59 and len(minute) == 2
    except ValueError:
        return False


# -- storage -------------------------------------------------------------------
def _path():
    from TwitchChannelPointsMiner.classes.Settings import Settings

    folder = getattr(Settings, "analytics_path", None)
    return os.path.join(folder, FILE_NAME) if folder else None


def _empty_day():
    day = {kind: 0 for kind in KINDS}
    day.update(watch_count=0, streak_count=0, drops=0, badges=[])
    day.update({f"event_{key}": 0 for key in EVENT_KEYS})
    return day


def _day(key):
    entry = STATE.days.get(key)
    if entry is None:
        entry = STATE.days[key] = _empty_day()
    return entry


def load():
    with STATE.lock:
        if STATE.loaded:
            return
        STATE.loaded = True
    try:
        data = analytics_store.read_doc(DOC_NAME, _path(), None)
    except Exception:
        logger.debug("Tageszahlen nicht gelesen", exc_info=True)
        return
    if not isinstance(data, dict):
        return
    with STATE.lock:
        for key, value in (data.get("days") or {}).items():
            if isinstance(value, dict):
                merged = _empty_day()
                merged.update(value)
                STATE.days[key] = merged
        sent = data.get("sent_day")
        STATE.sent_day = sent if isinstance(sent, str) else None
        week = data.get("sent_week")
        STATE.sent_week = week if isinstance(week, str) else None


def save(force=False, now=None):
    now = time.time() if now is None else now
    with STATE.lock:
        if not STATE.dirty and not force:
            return False
        cutoff = shift_day(day_of(now), -KEEP_DAYS)
        for key in [k for k in STATE.days if k < cutoff]:
            del STATE.days[key]
        value = {
            "days": {k: dict(v) for k, v in STATE.days.items()},
            "sent_day": STATE.sent_day,
            "sent_week": STATE.sent_week,
        }
        STATE.dirty = False
        STATE.saved_at = now
    try:
        analytics_store.write_doc(DOC_NAME, _path(), value)
    except Exception:
        logger.debug("Tageszahlen nicht gespeichert", exc_info=True)
        return False
    return True


# -- recording -------------------------------------------------------------------
def record_points(reason, earned, counter=1, now=None):
    if not isinstance(earned, (int, float)) or isinstance(earned, bool):
        return
    now = time.time() if now is None else now
    kind = REASON_KIND.get(str(reason), "other")
    with STATE.lock:
        entry = _day(day_of(now))
        entry[kind] += int(earned)
        if counter > 0 and kind == "watch":
            entry["watch_count"] += counter
        if counter > 0 and kind == "streak":
            entry["streak_count"] += counter
        STATE.dirty = True


def record_event(name, now=None):
    if name not in EVENT_KEYS:
        return
    now = time.time() if now is None else now
    with STATE.lock:
        _day(day_of(now))[f"event_{name}"] += 1
        STATE.dirty = True


def record_drop(now=None):
    now = time.time() if now is None else now
    with STATE.lock:
        _day(day_of(now))["drops"] += 1
        STATE.dirty = True


def record_badge(name, now=None):
    now = time.time() if now is None else now
    with STATE.lock:
        badges = _day(day_of(now))["badges"]
        if name not in badges and len(badges) < 50:
            badges.append(str(name))
        STATE.dirty = True


# -- reading ---------------------------------------------------------------------
def total_of(entry):
    return sum(int(entry.get(kind, 0) or 0) for kind in KINDS)


def week_start(key):
    """The Monday of the week of a day."""

    value = datetime.strptime(key, "%Y-%m-%d")
    return (value - timedelta(days=value.weekday())).strftime("%Y-%m-%d")


def days_between(first, last):
    keys = []
    key = first
    while key <= last:
        keys.append(key)
        key = shift_day(key, 1)
    return keys


def block(key, last=None, weekly=False):
    """The figures of one day, or of the days ``key`` to ``last`` summed."""

    keys = days_between(key, last) if last else [key]
    result = _empty_day()
    with STATE.lock:
        for one in keys:
            entry = STATE.days.get(one)
            if entry is None:
                continue
            for name, value in entry.items():
                if name == "badges":
                    for badge in value or []:
                        if badge not in result["badges"]:
                            result["badges"].append(badge)
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    result[name] = result.get(name, 0) + value
    result["day"] = key
    result["last_day"] = last or key
    result["weekly"] = bool(weekly)
    result["total"] = total_of(result)
    return result


def average_same_weekday(key):
    """Average total of the last 4 same weekdays before ``key`` (only days
    that have numbers); ``None`` without any."""

    totals = []
    with STATE.lock:
        for weeks in range(1, 5):
            entry = STATE.days.get(shift_day(key, -7 * weeks))
            if entry is not None:
                totals.append(total_of(entry))
    if not totals:
        return None
    return sum(totals) / len(totals)


def average_previous_weeks(monday):
    """Average total of the 4 weeks before the week starting ``monday``
    (only weeks with numbers)."""

    totals = []
    for weeks in range(1, 5):
        first = shift_day(monday, -7 * weeks)
        with STATE.lock:
            present = any(
                shift_day(first, offset) in STATE.days for offset in range(7)
            )
        if present:
            totals.append(block(first, shift_day(first, 6))["total"])
    if not totals:
        return None
    return sum(totals) / len(totals)


def compare(entry):
    if entry.get("weekly"):
        average = average_previous_weeks(entry["day"])
    else:
        average = average_same_weekday(entry["day"])
    if average is None:
        return {"average": None, "percent": None}
    percent = None if average == 0 else round((entry["total"] - average) / average * 100)
    return {"average": round(average), "percent": percent}


def periods(now, period):
    """``((label, first, last), (label, first, last))`` of the current and
    the previous day or week."""

    today = day_of(now)
    if period == "week":
        monday = week_start(today)
        before = shift_day(monday, -7)
        return (
            ("Diese Woche (bisher)", monday, today),
            ("Letzte Woche", before, shift_day(monday, -1)),
        )
    yesterday = shift_day(today, -1)
    return (("Heute (bisher)", today, today), ("Gestern", yesterday, yesterday))


def summary(now=None, period="day", current_streaks=None):
    """The figures of the current and the previous day or week with the
    comparison.  Pure data."""

    now = time.time() if now is None else now
    period = "week" if period == "week" else "day"
    db = database()
    if db is not None:
        key = (period, int(now // CACHE_SECONDS))
        result = _CACHE.get(key)
        if result is None:
            try:
                result = db_summary(db, now, period)
                _CACHE.clear()
                _CACHE[key] = result
            except Exception:
                logger.debug("Übersicht aus der Datenbank fehlgeschlagen", exc_info=True)
        if result is not None:
            result = dict(result)
            if current_streaks is not None:
                result["streaks_aktuell"] = current_streaks
            return result
    result = {"period": period, "labels": dict(LABELS)}
    for name, (label, first, last) in zip(("aktuell", "vorher"), periods(now, period)):
        entry = block(first, last, weekly=period == "week")
        entry["label"] = label
        entry["vergleich"] = compare(entry)
        result[name] = entry
    if current_streaks is not None:
        result["streaks_aktuell"] = current_streaks
    return result


# -- figures from the statistics database ---------------------------------------
# The memory counters above only know what happened since the last start.  The
# real source is ``eranio_series`` (one row per credit: login, x ms, y balance
# after, z reason): the points of a credit are the difference to the previous
# balance of the same channel.  Windows are Europe/Berlin: a day runs 00:00:00
# to 23:59:59, a week Monday 00:00:00 to Sunday 23:59:59.
LOOKBACK_MS = 3 * 86400 * 1000
CACHE_SECONDS = 60
SERIES_REASON = {"WATCH": "watch", "CLAIM": "claim", "WATCH_STREAK": "streak", "RAID": "raid"}
_CACHE = {}


def database():
    """The active statistics database (sqlite mode) or ``None``."""

    try:
        if analytics_store.uses_db():
            return analytics_store.STATE.db
    except Exception:
        pass
    return None


def _ms(moment):
    return int(moment.timestamp() * 1000)


def day_start(moment):
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def week_window(now_dt, weeks_back=0):
    """Monday 00:00 of the week ``weeks_back`` weeks ago and the matching
    moment (same weekday and time) inside it."""

    monday = day_start(now_dt) - timedelta(days=now_dt.weekday())
    monday = (monday.replace(tzinfo=None) - timedelta(weeks=weeks_back)).replace(tzinfo=now_dt.tzinfo)
    same = (now_dt.replace(tzinfo=None) - timedelta(weeks=weeks_back)).replace(tzinfo=now_dt.tzinfo)
    return monday, same


# One credit is the difference to the previous balance of the channel.  The
# credited amount itself is not stored, so a difference is checked before it
# counts: it must be positive and at most the cap of its kind (a balance that
# jumped by a bonus or a gap in the rows is not one credit).  A credit without
# a usable difference (first row of a channel, or an implausible jump) counts
# with the usual value of its reason, the same as the base credits it: watch
# 10 to 20, claim 50, raid 250, watch streak 300 to 450.
CREDIT_CAP = {"watch": 600, "claim": 600, "streak": 5000, "raid": 5000, "other": 5000}
CREDIT_DEFAULT = {"watch": 12, "claim": 50, "streak": 350, "raid": 250}


def credit_value(kind, diff):
    """Points of one credit from the balance difference ``diff`` (None for a
    row without predecessor); 0 when nothing sensible can be said."""

    if isinstance(diff, (int, float)) and diff > 0:
        if diff <= CREDIT_CAP.get(kind, 5000):
            return int(round(diff))
    elif isinstance(diff, (int, float)):
        # A fall is spending or a lost bet, never a credit.
        return 0
    return CREDIT_DEFAULT.get(kind, 0)


def _credit_query(db, first_ms, end_ms):
    return db.reader().execute(
        "SELECT x, z, d FROM ("
        " SELECT x, z, y - LAG(y) OVER (PARTITION BY login ORDER BY x, id) AS d"
        " FROM eranio_series WHERE x >= ? AND x < ?)"
        " WHERE x >= ? AND (d IS NULL OR d > 0) ORDER BY x",
        (first_ms - LOOKBACK_MS, end_ms, first_ms),
    ).fetchall()


def series_points(db, first, end):
    """Points per kind credited in ``[first, end)`` (aware datetimes), from
    the balance differences (see ``credit_value``)."""

    result = {kind: 0 for kind in KINDS}
    result.update(watch_count=0, streak_count=0)
    for _, kind, points in credit_rows(db, first, end):
        result[kind] += points
        if kind == "watch":
            result["watch_count"] += 1
        elif kind == "streak":
            result["streak_count"] += 1
    return result


def notify_counts(db, first, end):
    """Events and badges from the sent-message keys (one key per thing)."""

    low, high = first.timestamp(), end.timestamp()
    rows = db.reader().execute(
        "SELECT art, schluessel FROM eranio_notify_sent WHERE gesendet_am >= ? AND gesendet_am < ?",
        (low, high),
    ).fetchall()
    counts = {name: 0 for name in EVENT_KEYS}
    badges = []
    for kind, key in rows:
        name = {"streak_rescued": "rescued", "streak_broken": "broken", "streak_failed": "failed", "streak_lost": "lost"}.get(kind)
        if name:
            counts[name] += 1
        elif kind == "badge":
            label = str(key).split("|", 1)[-1]
            if label and label not in badges:
                badges.append(label)
    return counts, badges


def claimed_drops(db, first, end):
    """Drops (without badges) and badge names credited in ``[first, end)``."""

    drops, badges = 0, []
    try:
        rows = db.drops_claimed_between(first.timestamp(), end.timestamp())
    except Exception:
        rows = []
    for name, _game, is_badge in rows:
        if is_badge:
            if name and name not in badges:
                badges.append(str(name))
        else:
            drops += 1
    return {"drops": drops, "badges": badges}


def db_block(db, first, end, weekly=False, label=None, partial=False):
    """The figures of ``[first, end)`` completely from the database."""

    result = _empty_day()
    result.update(series_points(db, first, end))
    counts, badges = notify_counts(db, first, end)
    last_day = (end - timedelta(seconds=1)).strftime("%Y-%m-%d")
    first_day = first.strftime("%Y-%m-%d")
    memory = block(first_day, last_day)
    for name in EVENT_KEYS:
        result[f"event_{name}"] = counts[name] or int(memory.get(f"event_{name}", 0) or 0)
    claimed = claimed_drops(db, first, end)
    result["badges"] = list(badges)
    for name in claimed["badges"]:
        if name not in result["badges"]:
            result["badges"].append(name)
    if not result["badges"]:
        result["badges"] = list(memory.get("badges") or [])
    # Gutgeschriebene Drops stehen dauerhaft in eranio_drops_claimed; der Zaehler im Speicher
    # gilt nur, solange dort noch nichts steht (Bestand vor 3.3.15).
    result["drops"] = claimed["drops"] or int(memory.get("drops", 0) or 0)
    result.update(day=first_day, last_day=last_day, weekly=bool(weekly), partial=bool(partial))
    result["total"] = total_of(result)
    if label:
        result["label"] = label
    return result


def db_compare(db, entry, spans):
    """Average of the equally long ``spans`` (list of ``(first, end)``) that
    hold any credit, and the difference in percent."""

    totals = []
    for first, end in spans:
        points = series_points(db, first, end)
        total = total_of(points)
        if total or db.reader().execute(
            "SELECT 1 FROM eranio_series WHERE x >= ? AND x < ? LIMIT 1", (_ms(first), _ms(end))
        ).fetchone():
            totals.append(total)
    if not totals:
        return {"average": None, "percent": None}
    average = sum(totals) / len(totals)
    percent = None if average == 0 else round((entry["total"] - average) / average * 100)
    return {"average": round(average), "percent": percent}


def _day_spans(first, end):
    """The same time span on the last 4 same weekdays."""

    spans = []
    for weeks in range(1, 5):
        shift = timedelta(weeks=weeks)
        spans.append(
            (
                (first.replace(tzinfo=None) - shift).replace(tzinfo=first.tzinfo),
                (end.replace(tzinfo=None) - shift).replace(tzinfo=end.tzinfo),
            )
        )
    return spans


def _shift(moment, weeks):
    return (moment.replace(tzinfo=None) - timedelta(weeks=weeks)).replace(tzinfo=moment.tzinfo)


def credit_rows(db, first, end):
    """``(x ms, kind, points)`` of every credit in ``[first, end)``."""

    result = []
    for x, reason, diff in _credit_query(db, _ms(first), _ms(end)):
        key = str(reason or "").strip().upper().replace(" ", "_")
        kind = SERIES_REASON.get(key, "other")
        points = credit_value(kind, diff)
        if points > 0:
            result.append((x, kind, points))
    return result


def bucket_totals(db, spans):
    """Points per kind for each ``(first, end)`` span (spans are sorted and
    do not overlap), from one query."""

    if not spans:
        return []
    rows = credit_rows(db, spans[0][0], max(end for _, end in spans))
    out = []
    for first, end in spans:
        low, high = _ms(first), _ms(end)
        entry = {kind: 0 for kind in KINDS}
        for x, kind, points in rows:
            if low <= x < high:
                entry[kind] += points
        entry["total"] = sum(entry[kind] for kind in KINDS)
        out.append(entry)
    return out


def _has_data(db, first, end):
    return db.reader().execute(
        "SELECT 1 FROM eranio_series WHERE x >= ? AND x < ? LIMIT 1", (_ms(first), _ms(end))
    ).fetchone() is not None


def db_course(db, now_dt, period):
    """Hours of today (00 to the current hour) or days of this week (Mo to
    today) against the average of the last 4 same weekdays / 4 weeks over the
    same span.  Server side, one entry per bucket."""

    tz = now_dt.tzinfo
    today = day_start(now_dt)
    if period == "week":
        start = today - timedelta(days=now_dt.weekday())
        start = start.replace(tzinfo=None).replace(tzinfo=tz)
        buckets = []
        for index in range(now_dt.weekday() + 1):
            first = (start.replace(tzinfo=None) + timedelta(days=index)).replace(tzinfo=tz)
            end = (first.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=tz)
            buckets.append((first, min(end, now_dt), ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")[index], end))
        unit = "day"
    else:
        buckets = []
        for hour in range(now_dt.hour + 1):
            first = (today.replace(tzinfo=None) + timedelta(hours=hour)).replace(tzinfo=tz)
            end = (first.replace(tzinfo=None) + timedelta(hours=1)).replace(tzinfo=tz)
            buckets.append((first, min(end, now_dt), f"{hour:02d}", end))
        unit = "hour"
    current = bucket_totals(db, [(first, clip) for first, clip, _, _ in buckets])
    windows = []
    for weeks in range(1, 5):
        spans = [(_shift(first, weeks), _shift(clip, weeks)) for first, clip, _, _ in buckets]
        if _has_data(db, _shift(buckets[0][0], weeks), _shift(buckets[-1][1], weeks)):
            windows.append(bucket_totals(db, spans))
    entries = []
    for index, (first, clip, label, end) in enumerate(buckets):
        entry = dict(current[index])
        average = None
        average_kinds = {kind: 0 for kind in KINDS}
        if windows:
            average = sum(win[index]["total"] for win in windows) / len(windows)
            for kind in KINDS:
                average_kinds[kind] = round(sum(win[index][kind] for win in windows) / len(windows))
        entry.update(
            label=label,
            von=first.strftime("%d.%m. %H:%M"),
            bis=end.strftime("%H:%M") if unit == "hour" else end.strftime("%d.%m."),
            partial=clip < end,
            average=None if average is None else round(average),
            average_kinds=average_kinds,
        )
        if average is not None:
            entry["diff"] = entry["total"] - round(average)
            entry["percent"] = None if average == 0 else round((entry["total"] - average) / average * 100)
        entries.append(entry)
    return {"unit": unit, "buckets": entries, "weeks": len(windows)}


def db_summary(db, now, period):
    tz = zone()
    now_dt = datetime.fromtimestamp(now, tz)
    clock = now_dt.strftime("%H:%M")
    result = {"period": period, "labels": dict(LABELS)}
    if period == "week":
        monday, same = week_window(now_dt)
        last_monday, _ = week_window(now_dt, 1)
        windows = (
            ("aktuell", monday, now_dt, f"Diese Woche (bis jetzt, {clock})", True, [week_window(now_dt, n) for n in range(1, 5)]),
            ("vorher", last_monday, monday, f"Letzte Woche (Mo {german_date(last_monday.strftime('%Y-%m-%d'), True)} bis So {german_date((monday - timedelta(days=1)).strftime('%Y-%m-%d'), True)})", False, None),
        )
    else:
        today = day_start(now_dt)
        yesterday = (today.replace(tzinfo=None) - timedelta(days=1)).replace(tzinfo=tz)
        windows = (
            ("aktuell", today, now_dt, f"Heute (bis jetzt, {clock})", True, _day_spans(today, now_dt)),
            ("vorher", yesterday, today, "Gestern", False, None),
        )
    for name, first, end, label, partial, spans in windows:
        entry = db_block(db, first, end, weekly=period == "week", label=label, partial=partial)
        if spans is None:
            if period == "week":
                spans = [(week_window(now_dt, n + 1)[0], week_window(now_dt, n)[0]) for n in range(1, 5)]
            else:
                spans = _day_spans(first, end)
        entry["vergleich"] = db_compare(db, entry, spans)
        result[name] = entry
    result["verlauf"] = db_course(db, now_dt, period)
    return result


def german_date(day, short=False):
    """``2026-12-19`` -> ``19.12.2026`` (``19.12.`` when short)."""

    value = datetime.strptime(day, "%Y-%m-%d")
    return value.strftime("%d.%m.") if short else value.strftime("%d.%m.%Y")


def _fmt(number):
    return f"{int(number):,}".replace(",", ".")


def message_text(entry):
    """The text of the daily or weekly message for one block."""

    weekly = bool(entry.get("weekly"))
    head = (
        f"Woche {german_date(entry['day'], True)} bis {german_date(entry['last_day'])}"
        if weekly
        else german_date(entry["day"])
    )
    lines = [f"Punkte {head}: {_fmt(entry['total'])}"]
    parts = [f"{LABELS[kind]} {_fmt(entry[kind])}" for kind in KINDS if entry.get(kind)]
    if parts:
        lines.append(", ".join(parts))
    comparison = entry.get("vergleich") or compare(entry)
    if comparison["average"] is not None:
        text = (
            "Schnitt der letzten 4 Wochen: " if weekly else "Schnitt der letzten 4 gleichen Wochentage: "
        ) + _fmt(comparison["average"])
        if comparison["percent"] is not None:
            text += f" ({comparison['percent']:+d} %)"
        lines.append(text)
    lines.append(
        f"Streak-Gutschriften: {entry.get('streak_count', 0)}, "
        f"Serien geschützt: {entry.get('event_rescued', 0)}, "
        f"abgebrochen: {entry.get('event_broken', 0)}, "
        f"verloren: {entry.get('event_lost', 0)}"
    )
    badges = entry.get("badges") or []
    lines.append(
        f"Neue Abzeichen: {', '.join(badges) if badges else 'keine'}; "
        f"Drops gutgeschrieben: {entry.get('drops', 0)}"
    )
    return "\n".join(lines)


# -- the daily message -------------------------------------------------------------
def _full_entry(first_key, end_key, weekly):
    """A complete day or week ``[first_key, end_key)`` with its comparison,
    from the database when there is one."""

    db = database()
    if db is not None:
        try:
            tz = zone()
            first = datetime.strptime(first_key, "%Y-%m-%d").replace(tzinfo=tz)
            end = datetime.strptime(end_key, "%Y-%m-%d").replace(tzinfo=tz)
            entry = db_block(db, first, end, weekly=weekly)
            if weekly:
                spans = [
                    ((first.replace(tzinfo=None) - timedelta(weeks=n)).replace(tzinfo=tz),
                     (end.replace(tzinfo=None) - timedelta(weeks=n)).replace(tzinfo=tz))
                    for n in range(1, 5)
                ]
            else:
                spans = _day_spans(first, end)
            entry["vergleich"] = db_compare(db, entry, spans)
            return entry
        except Exception:
            logger.debug("Tageszahlen aus der Datenbank fehlgeschlagen", exc_info=True)
    last = shift_day(end_key, -1)
    entry = block(first_key, last, weekly=weekly) if weekly else block(first_key)
    entry["vergleich"] = compare(entry)
    return entry


def send_time():
    from TwitchChannelPointsMiner.eranio import dashboard

    value = dashboard.text_option("gotify_daily_time")
    return value if value and valid_time(value) else DEFAULT_TIME


def due(now=None):
    """The day to report (yesterday) when the message is due, else None."""

    now = time.time() if now is None else now
    moment = datetime.fromtimestamp(now, zone())
    hour, minute = (int(part) for part in send_time().split(":"))
    if (moment.hour, moment.minute) < (hour, minute):
        return None
    today = moment.strftime("%Y-%m-%d")
    with STATE.lock:
        if STATE.sent_day == today:
            return None
    return shift_day(today, -1)


def send_weekly(now=None):
    """Mondays at the set time: the message of the week before, once."""

    from TwitchChannelPointsMiner.eranio import notify

    now = time.time() if now is None else now
    moment = datetime.fromtimestamp(now, zone())
    hour, minute = (int(part) for part in send_time().split(":"))
    if moment.weekday() != 0 or (moment.hour, moment.minute) < (hour, minute):
        return False
    monday = moment.strftime("%Y-%m-%d")
    with STATE.lock:
        if STATE.sent_week == monday:
            return False
        STATE.sent_week = monday
        STATE.dirty = True
    first = shift_day(monday, -7)
    entry = _full_entry(first, monday, weekly=True)
    return notify.emit("weekly", message_text(entry), key=f"weekly|{monday}", title=f"Wochenübersicht {german_date(first, True)} bis {german_date(shift_day(monday, -1))}")


def send_daily(now=None):
    """Sends the message of yesterday once per day.  True when queued."""

    from TwitchChannelPointsMiner.eranio import notify

    now = time.time() if now is None else now
    key = due(now)
    if key is None:
        return False
    today = shift_day(key, 1)
    with STATE.lock:
        STATE.sent_day = today
        STATE.dirty = True
    entry = _full_entry(key, today, weekly=False)
    return notify.emit("daily", message_text(entry), key=f"daily|{key}", title=f"Tagesübersicht {german_date(key)}")

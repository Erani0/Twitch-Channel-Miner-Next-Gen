"""Push messages to a Gotify server.

Only important things are sent, no success flood.  Settings (``ERANIO_CONFIG``,
settings page "Meldungen"; the environment ``ERANIO_GOTIFY_URL`` and
``ERANIO_GOTIFY_TOKEN`` win):

- ``gotify_url`` and ``gotify_token``: both needed, otherwise nothing is sent.
- one switch per kind of message (``gotify_<group>``, default on) and one
  priority per kind (``gotify_priority_<kind>``, 0 to 10).

The token travels only in the header ``X-Gotify-Key``, is never logged and
never given back by the settings page (it shows "gesetzt").

Sending never blocks the caller: messages go to a bounded queue that one
worker thread empties, every request has a time limit, a failure is only a
warning.  Own kinds are separate from the base notifier ``classes/Gotify.py``
(which sends log events to an endpoint written in the config).
"""

import hashlib
import logging
import os
import queue
import re
import threading
import time

import requests

logger = logging.getLogger(__name__)

ENV_URL = "ERANIO_GOTIFY_URL"
ENV_TOKEN = "ERANIO_GOTIFY_TOKEN"
TIMEOUT = (5, 10)
QUEUE_SIZE = 100
DROP_INTERVAL_SECONDS = 30 * 60
DEDUPE_SECONDS = 15 * 60
TEST_PRIORITY = 8
SENT_KEEP_SECONDS = 30 * 86400
# Waiting times before the 2nd, 3rd and 4th try of a message Gotify did not take.
RETRY_DELAYS = (60, 300, 900)

# kind: (switch, priority key, default priority, default title)
KINDS = {
    "login_invalid": ("gotify_login", "gotify_priority_login", 10, "Anmeldung ungültig"),
    "watchdog_alarm": ("gotify_watchdog", "gotify_priority_watchdog", 10, "Wächter-Alarm"),
    "watchdog_clear": ("gotify_watchdog", "gotify_priority_watchdog_clear", 8, "Wächter-Entwarnung"),
    "streak_broken": ("gotify_streak", "gotify_priority_streak_broken", 10, "Watch-Streak abgebrochen"),
    "streak_failed": ("gotify_streak", "gotify_priority_streak_failed", 10, "Schutz nicht möglich"),
    "streak_lost": ("gotify_streak", "gotify_priority_streak_lost", 10, "Watch-Streak verloren"),
    "streak_rescued": ("gotify_streak", "gotify_priority_streak_rescued", 8, "Watch-Streak geschützt"),
    "badge_new": ("gotify_badge_new", "gotify_priority_badge_new", 8, "Neues Abzeichen verfügbar"),
    "badge": ("gotify_badge", "gotify_priority_badge", 8, "Abzeichen gutgeschrieben"),
    "drop": ("gotify_drop", "gotify_priority_drop", 5, "Drops gutgeschrieben"),
    "daily": ("gotify_daily", "gotify_priority_daily", 5, "Tagesübersicht"),
    "weekly": ("gotify_weekly", "gotify_priority_weekly", 5, "Wochenübersicht"),
    "streak_danger": ("gotify_streak_danger", "gotify_priority_streak_danger", 8, "Watch-Streak in Gefahr"),
    "badge_gone": ("gotify_badge_gone", "gotify_priority_badge_gone", 8, "Abzeichen bald nicht mehr schaffbar"),
    "disk": ("gotify_disk", "gotify_priority_disk", 8, "Speicherplatz knapp"),
    "transport_switch": ("gotify_transport", "gotify_priority_transport", 8, "Versandweg gewechselt"),
    "transport_back": ("gotify_transport", "gotify_priority_transport_back", 8, "Versandweg zurück"),
    "claims_route_poll": ("gotify_claims_route", "gotify_priority_claims_route", 8, "Bonus-Kisten: eigene Abfrage"),
    "claims_route_push": ("gotify_claims_route", "gotify_priority_claims_route_back", 8, "Bonus-Kisten: wieder PubSub"),
}
SWITCHES = sorted({value[0] for value in KINDS.values()})
PRIORITY_KEYS = [value[1] for value in KINDS.values()]
# Every key of ``ERANIO_CONFIG`` that belongs to this feature.
CONFIG_KEYS = (
    ("gotify_url", "gotify_token", "gotify_daily_time", "gotify_badge_image_url", "watchdog", "watchdog_restart")
    + tuple(SWITCHES)
    + tuple(PRIORITY_KEYS)
)


class NotifyState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        previous = getattr(self, "queue", None)
        if previous is not None:
            try:
                previous.put_nowait(None)  # ends the old worker
            except queue.Full:
                pass
        self.account = None
        self.original = None
        self.queue = None
        self.worker = None
        self.sent_at = {}
        self.pending_drops = []
        self.drops_sent_at = 0.0
        self.handler = None
        self.failures = 0
        self.sent_keys = {}
        self.pruned_at = 0.0
        self.probe = False


STATE = NotifyState()


# -- sent keys: every message only once, also after a restart -------------------
def _database():
    """The analytics database when it is active (table ``eranio_notify_sent``)."""

    try:
        from TwitchChannelPointsMiner.eranio import analytics_store

        return analytics_store.STATE.db
    except Exception:
        return None


def claim(key, kind, wall=None):
    """True when the key is new and now remembered (database, 30 days; memory
    only while there is no database), False when it was sent before."""

    wall = time.time() if wall is None else wall
    with STATE.lock:
        if key in STATE.sent_keys:
            return False
        db = None if STATE.probe else _database()
        if db is not None:
            try:
                if wall - STATE.pruned_at > 3600:
                    STATE.pruned_at = wall
                    db.notify_prune(SENT_KEEP_SECONDS, wall)
                if not db.notify_claim(key, kind, wall):
                    STATE.sent_keys[key] = wall
                    return False
            except Exception:
                logger.debug("Gotify: Zustand nicht in der Datenbank", exc_info=True)
        STATE.sent_keys[key] = wall
        for old in [k for k, stamp in STATE.sent_keys.items() if wall - stamp > SENT_KEEP_SECONDS]:
            del STATE.sent_keys[old]
        return True


def was_sent(key):
    """True when the key is reserved or delivered (memory of this run)."""

    with STATE.lock:
        return key in STATE.sent_keys


def release(key):
    """Takes a key back that was reserved but never delivered, so the same
    message can be reported again later."""

    with STATE.lock:
        STATE.sent_keys.pop(key, None)
        db = None if STATE.probe else _database()
        if db is not None:
            try:
                db.notify_release(key)
            except Exception:
                logger.debug("Gotify: Schlüssel nicht freigegeben", exc_info=True)


def derived_key(kind, title, message):
    """Stable key for a caller that gives none: kind + title + text."""

    digest = hashlib.sha1(f"{title}\n{message}".encode("utf-8", "replace")).hexdigest()[:16]
    return f"{kind}|{digest}"


# -- settings -----------------------------------------------------------------
def _option(name, default):
    from TwitchChannelPointsMiner.eranio import dashboard

    return dashboard.option(name, default)


def _text(name):
    from TwitchChannelPointsMiner.eranio import dashboard

    return dashboard.text_option(name)


def original_connection():
    """Address and token of the base notifier (``LoggerSettings(gotify=Gotify(
    endpoint=".../message?token=..."))``) when one is set: both Gotify settings
    are one system, so this connection is used when ``gotify_url`` and
    ``gotify_token`` are empty."""

    from TwitchChannelPointsMiner.classes.Gotify import split_endpoint

    return split_endpoint(getattr(STATE.original, "endpoint", None))


def url():
    value = os.environ.get(ENV_URL) or _text("gotify_url") or original_connection()[0]
    value = value.strip().rstrip("/") if isinstance(value, str) else ""
    return value if value.lower().startswith(("http://", "https://")) else None


def token():
    value = os.environ.get(ENV_TOKEN) or _text("gotify_token") or original_connection()[1]
    value = value.strip() if isinstance(value, str) else ""
    return value or None


def configured():
    return url() is not None and token() is not None


def switch_on(kind):
    return _option(KINDS[kind][0], True)


def priority_of(kind):
    from TwitchChannelPointsMiner.eranio import dashboard

    spec = KINDS[kind]
    return dashboard.int_option(spec[1], spec[2], 0, 10)


def title_text(title):
    account = STATE.account or "Miner"
    prefix = "[Probelauf] " if STATE.probe else ""
    return f"{prefix}Twitch-Miner {account}: {title}"


def _clean(text):
    """Error text without the token, whatever the library put into it."""

    text = str(text)
    secret = token()
    return text.replace(secret, "***") if secret else text


# -- sending ------------------------------------------------------------------
def _post(address, key, payload):
    # One sender for both systems: the base class talks to the server.
    from TwitchChannelPointsMiner.classes.Gotify import Gotify

    return Gotify.post_message(address, key, payload)


def _retry_later(job, attempt):
    """Puts the job into the queue again after the waiting time of the next
    try.  False when there is no further try (or the queue is full)."""

    if attempt >= len(RETRY_DELAYS):
        return False
    address, key, payload, claim_key = job[:4]

    def again():
        queued = STATE.queue
        if queued is None:
            return
        try:
            queued.put_nowait((address, key, payload, claim_key, attempt + 1))
        except queue.Full:
            if claim_key:
                release(claim_key)

    timer = threading.Timer(RETRY_DELAYS[attempt], again)
    timer.daemon = True
    timer.start()
    return True


def _deliver(job):
    address, key, payload = job[:3]
    claim_key = job[3] if len(job) > 3 else None
    attempt = job[4] if len(job) > 4 else 0
    try:
        response = _post(address, key, payload)
        status = getattr(response, "status_code", 200)
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        STATE.failures = 0
    except Exception as error:
        STATE.failures += 1
        if claim_key and _retry_later(job, attempt):
            logger.warning(
                "Gotify: Nachricht nicht gesendet (%s), neuer Versuch in %s Minuten",
                _clean(error),
                RETRY_DELAYS[attempt] // 60,
            )
            return
        logger.warning("Gotify: Nachricht nicht gesendet (%s)", _clean(error))
        if claim_key:
            logger.warning("Gotify: Nachricht endgültig aufgegeben, sie kann später erneut gemeldet werden")
            release(claim_key)


def _work(jobs):
    while True:
        job = jobs.get()
        if job is None:
            return
        try:
            _deliver(job)
        except Exception:
            logger.debug("Gotify worker", exc_info=True)


def _queue():
    with STATE.lock:
        if STATE.queue is None:
            STATE.queue = queue.Queue(maxsize=QUEUE_SIZE)
        if STATE.worker is None or not STATE.worker.is_alive():
            STATE.worker = threading.Thread(
                target=_work, args=(STATE.queue,), name="Gotify", daemon=True
            )
            STATE.worker.start()
        return STATE.queue


def md_escape(text):
    """Text for a markdown message: characters with a meaning are escaped."""

    out = []
    for char in str(text):
        out.append("\\" + char if char in "\\`*_{}[]()<>#+!|~" else char)
    return "".join(out)


IMAGE_CHECK_SECONDS = 5
BADGE_IMAGE = re.compile(r"^(https://static-cdn\.jtvnw\.net/badges/v1/([^/?#]+))/[123]$")


def delivers_image(address):
    try:
        with requests.get(address, timeout=IMAGE_CHECK_SECONDS, stream=True) as response:
            kind = str(response.headers.get("Content-Type") or "")
            return response.status_code == 200 and kind.startswith("image/")
    except requests.RequestException:
        return False


def large_badge_image(image):
    """Twitch lists earned badges with the 18 pixel picture; ``/3`` is the largest (72 pixels).
    ``gotify_badge_image_url`` names a server that delivers ``<address>/<id>`` larger than that;
    without an answer from it the picture comes from Twitch."""

    match = BADGE_IMAGE.match(image) if isinstance(image, str) else None
    if match is None:
        return image
    base = (_text("gotify_badge_image_url") or "").strip().rstrip("/")
    if base.lower().startswith(("http://", "https://")):
        own = f"{base}/{match.group(2)}"
        if delivers_image(own):
            return own
    return f"{match.group(1)}/3"


def with_image(message, image):
    """Markdown body with the picture as first line (hard line breaks)."""

    lines = str(message).split("\n")
    return f"![]({image})\n\n" + "  \n".join(lines)


def drop_line(text):
    """``Claim Game | Campaign | Reward`` -> ``Reward (Game)``."""

    line = str(text).strip()
    if line.startswith("Claim "):
        line = line[6:]
    parts = [part.strip() for part in line.split(" | ")]
    if len(parts) >= 3 and parts[0] and parts[-1]:
        return f"{parts[-1]} ({parts[0]})"
    return line


def _enqueue(title, message, priority, image=None, claim_key=None):
    address, key = url(), token()
    if address is None or key is None:
        return False
    payload = {
        "title": title_text(title),
        "message": str(message),
        "priority": int(priority),
    }
    if image:
        payload["message"] = with_image(message, image)
        payload["extras"] = {
            "client::display": {"contentType": "text/markdown"},
            "client::notification": {"bigImageUrl": image},
        }
    try:
        _queue().put_nowait((address, key, payload, claim_key, 0))
    except queue.Full:
        logger.warning("Gotify: Warteschlange voll, Nachricht verworfen")
        if claim_key:
            release(claim_key)
        return False
    return True


def emit(kind, message, title=None, dedupe=None, now=None, image=None, key=None):
    """Queue a message of a kind; False when it is off, not configured, a
    repeat or the queue is full.

    ``key`` is the stable identity of the thing reported, with its own data
    (for example ``streak_broken|login|started_at``): a key is sent once, never
    again, not even after a restart (kept 30 days in the database).  A new
    incident of the same channel has other data and is reported again.  Without
    a key one is built from kind, title and text.  Messages are never merged."""

    if kind not in KINDS or not configured() or not switch_on(kind):
        return False
    now = time.monotonic() if now is None else now
    key = str(key) if key else derived_key(kind, title or KINDS[kind][3], message)
    if dedupe is not None:
        with STATE.lock:
            last = STATE.sent_at.get(dedupe)
            if last is not None and now - last < DEDUPE_SECONDS:
                return False
    if not claim(key, kind):
        return False
    if dedupe is not None:
        with STATE.lock:
            STATE.sent_at[dedupe] = now
            if len(STATE.sent_at) > 500:
                for old in sorted(STATE.sent_at, key=STATE.sent_at.get)[:250]:
                    del STATE.sent_at[old]
    return _enqueue(title or KINDS[kind][3], message, priority_of(kind), image, claim_key=key)


def send_test():
    """The test message of the settings page.  Returns ``(ok, text)``."""

    if not configured():
        return False, "Adresse und Token fehlen."
    ok = _enqueue("Testnachricht", "Die Verbindung zu Gotify funktioniert.", TEST_PRIORITY)
    return ok, ("Testnachricht gesendet." if ok else "Die Warteschlange ist voll.")


# -- drops: one message per 30 minutes -----------------------------------------
def note_drop(text):
    with STATE.lock:
        if len(STATE.pending_drops) < 50:
            STATE.pending_drops.append(str(text))


def flush_drops(now=None):
    now = time.monotonic() if now is None else now
    with STATE.lock:
        if not STATE.pending_drops or now - STATE.drops_sent_at < DROP_INTERVAL_SECONDS:
            return False
        lines = list(STATE.pending_drops)
    if not configured() or not switch_on("drop"):
        with STATE.lock:
            STATE.pending_drops.clear()
        return False
    text = "\n".join(drop_line(line) for line in lines[:15])
    if len(lines) > 15:
        text += f"\n... und {len(lines) - 15} weitere"
    ok = emit("drop", text, key=derived_key("drop", "", text))
    with STATE.lock:
        STATE.pending_drops.clear()
        STATE.drops_sent_at = now
    return ok


# -- events of the base logger --------------------------------------------------
class EventHandler(logging.Handler):
    """Looks at the typed events of the base (``extra["event"]``), not at the
    text: drop claims and the rejected login."""

    def emit(self, record):
        try:
            from TwitchChannelPointsMiner.classes.Settings import Events

            event = getattr(record, "event", None)
            if event == Events.DROP_CLAIM:
                from TwitchChannelPointsMiner.eranio import daily_summary

                daily_summary.record_drop()
                note_drop(record.getMessage())
            elif (
                event == Events.CONFIGURATION
                and getattr(record, "force_alert", False)
                and record.levelno >= logging.ERROR
            ):
                emit(
                    "login_invalid",
                    "Twitch hat die gespeicherte Anmeldung abgelehnt. Der Miner startet "
                    "neu und braucht eine neue Anmeldung (Aktivierungscode im Log).",
                    dedupe="login_invalid",
                    key=f"login_invalid|{_today()}",
                )
        except Exception:
            pass


def install_handler():
    if STATE.handler is not None:
        return
    STATE.handler = EventHandler(level=logging.INFO)
    logging.getLogger("TwitchChannelPointsMiner").addHandler(STATE.handler)


def start(miner):
    STATE.account = getattr(miner, "username", None)
    STATE.original = getattr(getattr(miner, "logger_settings", None), "gotify", None)
    install_handler()
    try:
        from TwitchChannelPointsMiner.eranio import drops_claimed

        drops_claimed.install(miner)
    except Exception:
        logger.debug("Drop-Gutschriften nicht eingerichtet", exc_info=True)


# -- examples ---------------------------------------------------------------------
def _today():
    from datetime import datetime

    from TwitchChannelPointsMiner.eranio import daily_summary

    return datetime.now(daily_summary.zone()).strftime("%Y-%m-%d")


def _local(timestamp):
    from datetime import datetime

    from TwitchChannelPointsMiner.eranio import daily_summary

    return datetime.fromtimestamp(timestamp, daily_summary.zone()).strftime("%d.%m.%Y %H:%M")


EXAMPLE_BADGE_IMAGE = "https://static-cdn.jtvnw.net/badges/v1/bbbe0db0-a598-423e-86d0-f9fb98ca1933/3"


def examples(now=None):
    """One realistic example per kind: ``[(kind, title, message)]``.  All
    names and numbers are made up."""

    from TwitchChannelPointsMiner.eranio import badge_news, daily_summary

    now = time.time() if now is None else now
    since = _local(now - 62 * 60)
    deadline = _local(now + 20 * 3600)
    expired = _local(now - 3600)
    yesterday = daily_summary.shift_day(daily_summary.day_of(now), -1)
    block = daily_summary._empty_day()
    block.update(
        day=yesterday,
        watch=1340,
        claim=1050,
        streak=1250,
        raid=300,
        total=3940,
        streak_count=5,
        drops=2,
        badges=["Beispiel-Abzeichen"],
        event_rescued=1,
        event_broken=1,
        vergleich={"average": 3560, "percent": 11},
    )
    return [
        (
            "login_invalid",
            "Anmeldung ungültig",
            "Twitch hat die gespeicherte Anmeldung abgelehnt. Der Miner startet neu und "
            "braucht eine neue Anmeldung (Aktivierungscode im Log).",
        ),
        (
            "watchdog_alarm",
            "Wächter-Alarm",
            f"Seit {since} kommen kaum Punkte an: 3 Gutschriften in der letzten Stunde, "
            "erwartet etwa 22 (2 Kanäle live). Der Miner schaut, bekommt aber kaum Punkte.",
        ),
        (
            "watchdog_clear",
            "Wächter-Entwarnung",
            "Die Gutschriften fürs Zuschauen kommen wieder an (21 in der letzten Stunde, erwartet etwa 22).",
        ),
        (
            "streak_broken",
            "Watch-Streak abgebrochen",
            "Kanal: beispielkanal, Serie: 87 Streams.\n"
            f"Schutz möglich bis {deadline} (Europe/Berlin).\n"
            "Weg: Clip, sonst VOD, sonst der nächste Stream.",
        ),
        (
            "streak_rescued",
            "Watch-Streak geschützt",
            "Kanal: beispielkanal, Serie: 87 Streams.\nGeschützt mit einem Clip.",
        ),
        (
            "streak_failed",
            "Schutz nicht möglich",
            "Kanal: beispielkanal, Serie: 87 Streams.\nKein Clip und kein VOD gefunden. "
            f"Neuer Versuch im nächsten Stream, Frist bis {deadline}.",
        ),
        (
            "streak_lost",
            "Watch-Streak verloren",
            "Kanal: beispielkanal, Serie: 87 Streams.\n"
            f"Endgültig verloren: die Frist ist am {expired} abgelaufen.",
        ),
        (
            "badge_new",
            "Neues Abzeichen verfügbar",
            badge_news.message_text(_example_badge(False), markdown=True),
        ),
        (
            "badge_new",
            "Neues Abzeichen verfügbar",
            badge_news.message_text(_example_badge(True), markdown=True),
        ),
        (
            "badge",
            "Abzeichen gutgeschrieben",
            badge_text("Beispiel-Abzeichen", _example_badge(False), now),
        ),
        (
            "drop",
            "Drops gutgeschrieben",
            "Beispiel-Mütze (Beispiel-Spiel)\nBeispiel-Umhang (Beispiel-Spiel)",
        ),
        (
            "streak_danger",
            "Watch-Streak in Gefahr",
            "beispielkanal ist seit 2.5 Stunden live, die Watch-Streak (Serie: 87 Streams) ist für diesen "
            "Stream noch nicht gutgeschrieben.",
        ),
        (
            "badge_gone",
            "Abzeichen bald nicht mehr schaffbar",
            "Abzeichen Beispiel-Abzeichen (Beispiel-Kampagne): endet in weniger als 24 Stunden.",
        ),
        (
            "transport_switch",
            "Versandweg gewechselt",
            "Versandweg gewechselt: gql -> spade (Grund: 3 Kanäle ohne Gutschrift nach 15 Minuten, "
            "1 statt etwa 12 Gutschriften in der letzten Stunde). Der Miner meldet die Zuschauzeit ab jetzt "
            "über spade, ohne Neustart.",
        ),
        (
            "transport_back",
            "Versandweg zurück",
            "Versandweg zurück auf gql. Der Probebetrieb war erfolgreich, die Gutschriften kommen wieder an.",
        ),
        (
            "claims_route_poll",
            "Bonus-Kisten: eigene Abfrage",
            "Bonus-Kisten: Wechsel auf die eigene Abfrage (Grund: PubSub meldet seit 3 Minuten keine Kisten). "
            "Der Miner fragt die geschauten Kanäle jede Minute selbst, ohne Neustart.",
        ),
        (
            "claims_route_push",
            "Bonus-Kisten: wieder PubSub",
            "Bonus-Kisten: zurück auf PubSub. Es hat in den letzten Stunden wieder Kisten gemeldet.",
        ),
        (
            "disk",
            "Speicherplatz knapp",
            "Im Miner-Ordner sind nur noch 1.4 GB frei.",
        ),
        (
            "daily",
            f"Tagesübersicht {daily_summary.german_date(yesterday)}",
            daily_summary.message_text(block),
        ),
        (
            "weekly",
            "Wochenübersicht",
            daily_summary.message_text(
                dict(
                    block,
                    day=daily_summary.shift_day(yesterday, -6),
                    last_day=yesterday,
                    weekly=True,
                    total=block["total"] * 6,
                    vergleich={"average": 21000, "percent": 12},
                )
            ),
        ),
    ]


def _example_badge(channel):
    """Made up badge for the examples: global (game, 30 minutes) or channel."""

    from datetime import datetime, timedelta, timezone

    return {
        "key": "example",
        "name": "Beispiel-Abzeichen",
        "image": EXAMPLE_BADGE_IMAGE,
        "channel": channel,
        "channels": ["beispielkanal"] if channel else [],
        "condition": "Abo nötig" if channel else "30 Min. zuschauen",
        "target": None if channel else "Beispiel-Spiel",
        "until": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=3),
    }


def badge_text(name, item=None, when=None, markdown=True):
    """Text of the message "badge credited" (same layout as "badge available")."""

    from TwitchChannelPointsMiner.eranio import badge_news

    return badge_news.credited_text(name, item, when, markdown=markdown)


def send_examples(now=None):
    """Sends every example with the priority set for its kind.  Returns
    ``(ok, text)``."""

    if not configured():
        return False, "Adresse und Token fehlen."
    sent = 0
    for kind, title, message in examples(now):
        image = large_badge_image(EXAMPLE_BADGE_IMAGE) if kind in ("badge", "badge_new") else None
        if _enqueue(f"[Beispiel] {title}", message, priority_of(kind), image):
            sent += 1
    return sent > 0, f"{sent} Beispielmeldungen gesendet."


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m TwitchChannelPointsMiner.eranio.notify",
        description="Schickt je Meldungsart eine Beispielmeldung an Gotify.",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--beispiele", action="store_true")
    group.add_argument("--probelauf", action="store_true", help="echte Code-Pfade mit vorgetäuschten Zuständen")
    parser.add_argument("--user", required=True, help="Konto des Miners (für den Titel)")
    parser.add_argument("--folder", default=".", help="Ordner des Miners (enthält config/config.py)")
    args = parser.parse_args(argv)
    from TwitchChannelPointsMiner.eranio import config_file

    folder = os.path.abspath(args.folder)
    config_file.STATE.config_dir = os.path.join(folder, "config")
    STATE.account = args.user
    if args.probelauf:
        from TwitchChannelPointsMiner.eranio import probelauf

        ok, text = probelauf.run()
    else:
        ok, text = send_examples()
    if ok:
        deadline = time.time() + 30
        while STATE.queue is not None and not STATE.queue.empty() and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(1.0)
    print(text)
    if STATE.failures:
        print("Mindestens eine Meldung konnte nicht gesendet werden (siehe Warnung oben).")
    return 0 if ok and not STATE.failures else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(main())

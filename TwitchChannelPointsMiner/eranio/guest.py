"""Guest mode of the dashboard with a server side login.

Active only when a dashboard password is set (``CONFIG_PASSWORD``, the same
one the settings page uses).  Without it everything is visible as before, as
nobody could log in.  With it, a visitor without a valid cookie is a guest:

- the cookie ``miner_session`` is ``<expires>.<nonce>.<signature>``, the
  signature an HMAC-SHA256 over the first two parts with a random server key
  (stored in the database, otherwise in a file, created on first use) mixed
  with the password digest, so a changed password ends every session;
- HttpOnly, SameSite=Lax, Secure on https, 30 days;
- the password is checked with a constant time compare; 5 wrong tries per
  address lock the address for 15 minutes.

Which routes a guest gets and what they show is decided in
``eranio/dashboard.py`` (``guest_policy``).
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time

from flask import Response, request

logger = logging.getLogger(__name__)

COOKIE_NAME = "miner_session"
SESSION_SECONDS = 30 * 24 * 3600
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60
KEY_META = "session_key"
KEY_FILE = ".dashboard_session_key"


class GuestState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.digest = None
        self.key = None
        self.failures = {}

    @property
    def enabled(self):
        return self.digest is not None


STATE = GuestState()
# Other sign-ins (the settings page) that also count as signed in.
EXTRA_SESSIONS = []


def configure(password):
    """Turn guest mode on (a password is set) or off (None or empty)."""

    STATE.reset()
    if password:
        STATE.digest = hashlib.sha256(str(password).encode("utf-8")).digest()


def _server_key():
    from TwitchChannelPointsMiner.classes.Settings import Settings
    from TwitchChannelPointsMiner.eranio import analytics_store

    with STATE.lock:
        if STATE.key is not None:
            return STATE.key
        key = None
        db = analytics_store.STATE.db if analytics_store.uses_db() else None
        if db is not None:
            key = db.get_meta(KEY_META)
            if not key:
                key = secrets.token_hex(32)
                db.set_meta(KEY_META, key)
        else:
            folder = getattr(Settings, "analytics_path", None)
            path = os.path.join(folder, KEY_FILE) if folder else None
            if path and os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as handle:
                    key = handle.read().strip()
            if not key:
                key = secrets.token_hex(32)
                if path:
                    try:
                        with open(path, "w", encoding="utf-8") as handle:
                            handle.write(key)
                        os.chmod(path, 0o600)
                    except OSError:
                        logger.warning("Sitzungsschlüssel nicht gespeichert")
        STATE.key = key
        return key


def _signature(payload):
    secret = _server_key().encode("utf-8") + (STATE.digest or b"")
    return hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def make_cookie(now=None):
    now = time.time() if now is None else now
    payload = f"{int(now + SESSION_SECONDS)}.{secrets.token_urlsafe(12)}"
    return f"{payload}.{_signature(payload)}"


def cookie_valid(value, now=None):
    now = time.time() if now is None else now
    if not STATE.enabled or not value or value.count(".") != 2:
        return False
    expires, nonce, signature = value.split(".")
    try:
        if int(expires) < now:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(_signature(f"{expires}.{nonce}"), signature)


def is_guest():
    """True when guest mode is on and the request has no valid session."""

    if not STATE.enabled:
        return False
    if cookie_valid(request.cookies.get(COOKIE_NAME)):
        return False
    return not any(check() for check in EXTRA_SESSIONS)


MAX_FAILURE_ENTRIES = 1000


def trim_failures(failures, now, limit=MAX_FAILURE_ENTRIES):
    """Keeps a failure memory (address -> {count, until}) small: expired
    locks go first, then the oldest entries.  Call with the lock held."""

    if len(failures) <= limit:
        return
    for client in [c for c, e in failures.items() if e.get("until") and e["until"] <= now]:
        del failures[client]
    while len(failures) > limit:
        # Entries keep their insertion order: the first one is the oldest.
        del failures[next(iter(failures))]


def check_password(client, password, now=None):
    """``(ok, seconds locked)``."""

    now = time.time() if now is None else now
    with STATE.lock:
        entry = STATE.failures.get(client)
        if entry and entry["until"] > now:
            return False, int(entry["until"] - now) + 1
        if entry and entry["until"]:
            del STATE.failures[client]
    supplied = hashlib.sha256(str(password or "").encode("utf-8")).digest()
    if STATE.enabled and hmac.compare_digest(supplied, STATE.digest):
        with STATE.lock:
            STATE.failures.pop(client, None)
        return True, 0
    with STATE.lock:
        entry = STATE.failures.setdefault(client, {"count": 0, "until": 0})
        entry["count"] += 1
        if entry["count"] >= MAX_FAILURES:
            entry["until"] = now + LOCKOUT_SECONDS
            entry["count"] = 0
        trim_failures(STATE.failures, now)
    return False, 0


def _json(payload, status=200):
    response = Response(json.dumps(payload), status=status, mimetype="application/json")
    response.headers["Cache-Control"] = "no-store"
    return response


# Only the machine itself is trusted by default; a proxy in a private network
# (Docker, home network) has to be listed in ``trusted_proxies``.
DEFAULT_PROXIES = (
    "127.0.0.0/8",
    "::1/128",
)


def trusted_networks():
    """Loopback plus the entries of ``trusted_proxies`` (settings page
    or ``ERANIO_TRUSTED_PROXIES``, comma or space separated addresses/networks)."""

    from TwitchChannelPointsMiner.eranio import dashboard

    extra = os.environ.get("ERANIO_TRUSTED_PROXIES") or dashboard.text_option("trusted_proxies")
    entries = list(DEFAULT_PROXIES)
    if isinstance(extra, str):
        entries += [part for part in extra.replace(",", " ").split() if part]
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning("trusted_proxies: %r ist keine Adresse und wird ignoriert", entry)
    return networks


def _is_trusted(address, networks):
    try:
        parsed = ipaddress.ip_address(str(address).strip())
    except ValueError:
        return False
    return any(parsed in network for network in networks)


def from_trusted_proxy():
    return _is_trusted(request.remote_addr or "", trusted_networks())


def client_ip():
    """The real client address: the proxy headers count only when the
    request comes from a trusted proxy (otherwise anybody could fake them)."""

    remote = request.remote_addr or "unbekannt"
    networks = trusted_networks()
    if not _is_trusted(remote, networks):
        return remote
    forwarded = request.headers.get("X-Forwarded-For", "")
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, networks):
            try:
                return str(ipaddress.ip_address(hop))
            except ValueError:
                return remote
    real = request.headers.get("X-Real-IP", "").strip()
    if real:
        try:
            return str(ipaddress.ip_address(real))
        except ValueError:
            pass
    return remote


_PROXY_LOGGED = {"done": False}


def _log_proxy_once(trusted, has_proto):
    """One debug line (no secrets) that shows why a request counts as http."""

    if _PROXY_LOGGED["done"]:
        return
    _PROXY_LOGGED["done"] = True
    logger.debug(
        "Verbindung gilt als http: remote_addr=%s, vertrauter Proxy=%s, X-Forwarded-Proto gesendet=%s",
        request.remote_addr,
        trusted,
        has_proto,
    )


def secure_request():
    """True for https, also behind a trusted proxy that reports https."""

    if request.is_secure:
        return True
    trusted = from_trusted_proxy()
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if trusted and proto == "https":
        return True
    _log_proxy_once(trusted, bool(proto))
    return False


def set_session_cookie(response):
    response.set_cookie(
        COOKIE_NAME,
        make_cookie(),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=secure_request(),
        path="/",
    )
    return response


def install(app):
    def login():
        wants_json = request.is_json
        body = request.get_json(silent=True) if wants_json else request.form
        body = body or {}
        ok, locked = check_password(client_ip(), body.get("password"))
        if locked:
            message = f"Zu viele Fehlversuche. Bitte in {locked // 60 + 1} Minuten erneut versuchen."
            return _json({"error": message}, 429)
        if not ok:
            logger.warning("Fehlgeschlagene Anmeldung am Dashboard.")
            return _json({"error": "Das Passwort ist falsch."}, 401)
        if wants_json:
            return set_session_cookie(_json({"ok": True}))
        response = Response(status=303)
        response.headers["Location"] = "/"
        response.headers["Cache-Control"] = "no-store"
        return set_session_cookie(response)

    def logout():
        response = _json({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    def session():
        return _json({"guest_mode": STATE.enabled, "guest": is_guest()})

    app.add_url_rule("/login", "eranio_login", login, methods=["POST"])
    app.add_url_rule("/logout", "eranio_logout", logout, methods=["POST"])
    app.add_url_rule("/session", "eranio_session", session, methods=["GET"])

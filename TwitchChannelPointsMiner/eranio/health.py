"""Health check for an external monitoring.

A separate module, off by default.  To remove it: delete this file, the line
``health.install(...)`` in ``compat.analytics``, ``health.start(self)`` in
``compat.mine``, the two calls in ``analytics_hooks`` (``health.note_points``
and ``health.wrap_gql``) and the keys ``health_check``, ``health_token``,
``health_stale_hours`` in ``config_file``, ``settings_model``, the template
and ``settings.js``.

Switch ``health_check`` and the token come from the server: the token only
from the environment ``ERANIO_HEALTH_TOKEN`` (or ``health_token`` in the
server's own ``config.py``), never from the repository.  Without a switch
that is on, or with a wrong token, the route answers 404 like any unknown
address.  The answer carries no channel names, drops or account data.

    GET /health            with  Authorization: Bearer <token>
    GET /health/<token>
"""

import hmac
import json
import logging
import os
import threading
import time
from collections import deque

from flask import Response, request

logger = logging.getLogger(__name__)

ENV_TOKEN = "ERANIO_HEALTH_TOKEN"
ENV_SWITCH = "ERANIO_HEALTH_CHECK"
API_WINDOW_SECONDS = 30 * 60
API_FAILURES = 3
SAMPLE_SECONDS = 60


class HealthState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.miner = None
        self.started_at = time.time()
        self.last_points_at = None
        self.live_since = None
        self.api_failures = deque(maxlen=50)
        self.api_last_success = None
        self.thread = None
        self.stop = threading.Event()


STATE = HealthState()
_CACHE = {"stamp": None, "value": {}}


def _options():
    from TwitchChannelPointsMiner.eranio import config_file

    try:
        path = config_file.config_path()
        stamp = (str(path), os.path.getmtime(path))
    except OSError:
        return {}
    if _CACHE["stamp"] != stamp:
        try:
            value = config_file.runtime_eranio_options()
        except Exception:
            value = {}
        _CACHE.update(stamp=stamp, value=value)
    return _CACHE["value"]


def enabled():
    env = os.environ.get(ENV_SWITCH)
    if env:
        return env.strip().lower() in ("1", "true", "yes", "on")
    return _options().get("health_check") is True


def token():
    value = os.environ.get(ENV_TOKEN) or _options().get("health_token")
    return value if isinstance(value, str) and value else None


def stale_seconds():
    value = _options().get("health_stale_hours")
    hours = value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 2
    return hours * 3600


# -- measuring points -------------------------------------------------------------
def note_points(now=None):
    STATE.last_points_at = time.time() if now is None else now


def note_gql(ok, now=None):
    now = time.time() if now is None else now
    with STATE.lock:
        if ok:
            STATE.api_last_success = now
        else:
            STATE.api_failures.append(now)


def wrap_gql():
    """Count failed Twitch requests (after the base's own retries)."""

    from TwitchChannelPointsMiner.classes.gql.Integration import GQL

    for name in ("post_gql_request_single", "post_gql_request_batch"):
        original = getattr(GQL, name, None)
        if original is None or getattr(original, "_eranio_health", False):
            continue

        def make(original):
            def wrapped(self, *args, **kwargs):
                try:
                    result = original(self, *args, **kwargs)
                except Exception:
                    note_gql(False)
                    raise
                note_gql(True)
                return result

            wrapped._eranio_health = True
            return wrapped

        setattr(GQL, name, make(original))


def _live_followed(miner):
    from TwitchChannelPointsMiner.eranio import follows

    try:
        return any(
            getattr(s, "is_online", False) is True and follows.wants(s)
            for s in list(miner.streamers)
        )
    except Exception:
        return False


def sample(now=None):
    now = time.time() if now is None else now
    miner = STATE.miner
    if miner is None:
        return
    if _live_followed(miner):
        if STATE.live_since is None:
            STATE.live_since = now
    else:
        STATE.live_since = None


def start(miner):
    STATE.miner = miner
    if STATE.thread is not None and STATE.thread.is_alive():
        return
    STATE.stop = threading.Event()
    stop = STATE.stop

    def loop():
        while not stop.wait(SAMPLE_SECONDS):
            try:
                sample()
            except Exception:
                logger.debug("health sample failed", exc_info=True)

    STATE.thread = threading.Thread(target=loop, name="Health sample", daemon=True)
    STATE.thread.start()


# -- the answer ----------------------------------------------------------------------
def evaluate(now=None):
    from TwitchChannelPointsMiner.eranio import analytics_store

    now = time.time() if now is None else now
    miner = STATE.miner
    checks = {}
    try:
        login = getattr(getattr(miner, "twitch", None), "twitch_login", None)
        valid = login is not None and bool(login.get_auth_token())
    except Exception:
        valid = False
    checks["login"] = "ok" if valid else "fail"

    recent = [t for t in list(STATE.api_failures) if now - t <= API_WINDOW_SECONDS]
    healed = STATE.api_last_success is not None and recent and STATE.api_last_success > recent[-1]
    checks["twitch_api"] = "fail" if len(recent) >= API_FAILURES and not healed else "ok"

    db = analytics_store.STATE.db
    wanted = analytics_store.configured_mode()
    database_ok = analytics_store.STATE.last_error is None and (
        (db is not None and not db.failed) or wanted == "json"
    )
    if wanted != "json" and analytics_store.STATE.mode == "json":
        database_ok = False
    checks["database"] = "ok" if database_ok else "fail"

    since = max(STATE.live_since or 0, STATE.last_points_at or 0)
    stale = STATE.live_since is not None and now - since > stale_seconds()
    checks["points"] = "stale" if stale else "ok"
    age = now - (STATE.last_points_at if STATE.last_points_at is not None else STATE.started_at)

    if "fail" in checks.values():
        status = "fail"
    elif stale:
        status = "warn"
    else:
        status = "ok"
    return {"status": status, "checks": checks, "age_seconds": int(age)}


def install(app):
    def answer(supplied):
        expected = token()
        if not enabled() or expected is None or not supplied:
            return None
        if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            return None
        payload = evaluate()
        response = Response(
            json.dumps(payload),
            status=503 if payload["status"] == "fail" else 200,
            mimetype="application/json",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    def not_found():
        return Response("Not Found", status=404, mimetype="text/plain")

    def by_header():
        header = request.headers.get("Authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else ""
        return answer(supplied) or not_found()

    def by_path(supplied):
        return answer(supplied) or not_found()

    app.add_url_rule("/health", "eranio_health", by_header, methods=["GET"])
    app.add_url_rule("/health/<string:supplied>", "eranio_health_path", by_path, methods=["GET"])

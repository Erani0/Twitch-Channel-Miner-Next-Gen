"""Bounded online checks triggered by websocket viewcount messages.

The base started a new thread for every viewcount message. With hundreds of
streamers (one message about every 30 s each) and a slow Twitch request or a
held lock, those threads piled up until the container's thread limit was hit
("can't start new thread"). Here the checks run on a small shared pool:

- one pending or running check per streamer (a second request is dropped),
- at least ``MIN_INTERVAL_SECONDS`` between two checks of one streamer,
- ``MAX_WORKERS`` threads in total, however many messages arrive,
- a failure to start a thread is logged at most once a minute.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

MAX_WORKERS = 8
MIN_INTERVAL_SECONDS = 60
LOG_INTERVAL_SECONDS = 60
# Time per watcher cycle the minute watcher itself may spend refreshing
# discovered channels; the rest of the stale ones go to the pool.
SYNC_BUDGET_SECONDS = 3.0


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.pool = None
        self.in_flight = set()
        self.last_started = {}
        self.last_logged = {}
        self.dropped = 0

    def pool_or_create(self):
        if self.pool is None:
            self.pool = ThreadPoolExecutor(
                max_workers=MAX_WORKERS, thread_name_prefix="online-check"
            )
        return self.pool


STATE = _State()


def _log_limited(key, level, message, **kwargs):
    now = time.monotonic()
    with STATE.lock:
        if now - STATE.last_logged.get(key, -LOG_INTERVAL_SECONDS) < LOG_INTERVAL_SECONDS:
            return
        STATE.last_logged[key] = now
    logger.log(level, message, **kwargs)


def _run(twitch, streamer, username):
    try:
        twitch.check_streamer_online(streamer, blocking=False)
    except Exception:
        _log_limited(
            ("error", username),
            logging.ERROR,
            f"Exception raised while checking whether {username} is online",
            exc_info=True,
        )
    finally:
        with STATE.lock:
            STATE.in_flight.discard(username)


def submit(twitch, streamer):
    """Queue an online check for the streamer. Returns whether it was queued."""
    username = getattr(streamer, "username", None) or str(id(streamer))
    now = time.monotonic()
    with STATE.lock:
        if username in STATE.in_flight:
            STATE.dropped += 1
            return False
        last = STATE.last_started.get(username)
        if last is not None and now - last < MIN_INTERVAL_SECONDS:
            STATE.dropped += 1
            return False
        STATE.in_flight.add(username)
        STATE.last_started[username] = now
        pool = STATE.pool_or_create()
    try:
        pool.submit(_run, twitch, streamer, username)
    except RuntimeError as error:
        # No thread could be started (process limit) or the pool is shut down.
        with STATE.lock:
            STATE.in_flight.discard(username)
            STATE.last_started.pop(username, None)
        _log_limited(
            ("start", ""),
            logging.WARNING,
            f"Online check not started ({error}); the next message retries",
        )
        return False
    return True


def refresh_in_background(streamer):
    """Whether the minute watcher refreshes this stale streamer on the pool
    instead of itself: a channel that only drop discovery
    found and nobody watches right now. Such channels get no viewcount
    messages (pubsub_scope), so each is stale every 2 minutes; refreshing
    hundreds of them one by one in the watcher loop (about 1 s each) kept it
    from posting minute watched for ~10 minutes at a time. A watched or
    followed channel keeps the direct refresh, its data must be current."""
    from TwitchChannelPointsMiner.classes.entities.Streamer import is_drop_discovered
    from TwitchChannelPointsMiner.eranio import pubsub_scope

    return is_drop_discovered(streamer) and not pubsub_scope.wants_topics(streamer)


def submit_job(key, job, min_interval=MIN_INTERVAL_SECONDS):
    """Run ``job()`` once on the shared pool; same limits as submit().

    One pending or running job per key, at least ``min_interval`` seconds
    between two starts of a key. Returns whether it was queued.
    """
    now = time.monotonic()
    name = ("job", key)
    with STATE.lock:
        if name in STATE.in_flight:
            return False
        last = STATE.last_started.get(name)
        if last is not None and now - last < min_interval:
            return False
        STATE.in_flight.add(name)
        STATE.last_started[name] = now
        pool = STATE.pool_or_create()

    def run():
        try:
            job()
        except Exception:
            _log_limited(("job-error", key), logging.WARNING, f"Job {key} failed", exc_info=True)
        finally:
            with STATE.lock:
                STATE.in_flight.discard(name)

    try:
        pool.submit(run)
    except RuntimeError as error:
        with STATE.lock:
            STATE.in_flight.discard(name)
            STATE.last_started.pop(name, None)
        _log_limited(("start", ""), logging.WARNING, f"Job not started ({error})")
        return False
    return True

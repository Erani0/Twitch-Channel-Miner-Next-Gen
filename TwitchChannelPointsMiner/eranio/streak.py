import copy
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from TwitchChannelPointsMiner.classes.Settings import Priority

logger = logging.getLogger(__name__)

REWARD_LIST_OPERATION = {
    "operationName": "RewardList",
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "0b1471876d7647993731b9e3c6a13bf304c67fb31d07f06a945d42286ee377c4",
        }
    },
}
STREAM_LIVE_OPERATION = {
    "operationName": "WithIsStreamLiveQuery",
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "04e46329a6786ff3a81c01c50bfa5d725902507a0deb83b0edbf7abe7a3716ea",
        }
    },
}

FIRST_CHECK_WATCHED_MINUTES = 5
CHECK_INTERVAL_SECONDS = 180
GIVE_UP_WATCHED_MINUTES = 30
RETRY_PAUSE_SECONDS = 30 * 60
NO_POINTS_MINUTES = 10
NO_POINTS_PAUSE_SECONDS = 10 * 60
MAX_ROUNDS = 4
LATE_RETRY_PAUSE_SECONDS = 60 * 60
BADGE_SLOT_LIMIT = 2
STICKY_SLOT_MINUTES = 20
SLOT_STEP_MAX_SECONDS = 300
LOAN_MAX_SECONDS = 15 * 60
LOAN_COOLDOWN_SECONDS = 10 * 60
URGENT_EXPIRY_SECONDS = 12 * 3600
WARNING_THROTTLE_SECONDS = 15 * 60
GAVE_UP_CHECK_SECONDS = 15 * 60
# A channel that has been live this long may end its stream soon: it comes
# before fresh streams (after protections and expiring streaks).
LONG_LIVE_SECONDS = 3 * 3600
MEDIUM_FROM_DEFAULT = 50
HIGH_FROM_DEFAULT = 100
# A running place of a short streak is only taken over by a medium one when it
# has run less than this long.
TAKE_OVER_MAX_MINUTES = 5
# While a channel badge is watched alone an open streak breaks that for its few
# minutes: a high one at once, a medium one after this much live time of its
# channel, a small one (or one that is about to expire) later, so that several
# open streaks share one break. Streams of channels with a streak last two
# hours at least in nine of ten cases (own logs), so the small ones wait 90.
MEDIUM_WAIT_SECONDS = 15 * 60
SMALL_WAIT_SECONDS = 90 * 60
BREAK_SECONDS = 15 * 60


def parse_timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def is_synthetic_broadcast_id(broadcast_id):
    return broadcast_id is not None and ":" in str(broadcast_id)


def format_local(timestamp):
    return datetime.fromtimestamp(timestamp).strftime("%d.%m. %H:%M")


@dataclass
class MissedStream:
    started_at: float | None
    ended_at: float | None
    state: str
    expires_at: float | None
    broadcast_ids: tuple = ()


@dataclass
class Milestone:
    state: str
    value: int | None
    achievement_at: float | None
    expires_at: float | None
    missed: list = field(default_factory=list)


@dataclass
class LoanState:
    login: str
    started_at: float

    @property
    def expires_at(self):
        return self.started_at + LOAN_MAX_SECONDS


@dataclass
class LoanInfo:
    active: bool
    login: str | None
    started_at: float | None
    expires_at: float | None
    max_seconds: int
    cooldown_until: float


def parse_reward_list(data):
    channel = (data or {}).get("channel") or {}
    own = channel.get("self") or {}
    outer = own.get("watchStreakMilestone") or {}
    inner = outer.get("watchStreakMilestone") or {}
    try:
        value = int(inner.get("value")) if inner.get("value") is not None else None
    except (TypeError, ValueError):
        value = None
    missed = []
    for item in outer.get("missedStreams") or []:
        if not isinstance(item, dict):
            continue
        missed.append(
            MissedStream(
                started_at=parse_timestamp(item.get("startedAt")),
                ended_at=parse_timestamp(item.get("endedAt")),
                state=str(item.get("state") or ""),
                expires_at=parse_timestamp(item.get("expiresAt")),
                broadcast_ids=tuple(
                    str(entry.get("id"))
                    for entry in (item.get("broadcastIdentifiers") or [])
                    if isinstance(entry, dict) and entry.get("id")
                ),
            )
        )
    return Milestone(
        state=str(outer.get("state") or "NONE"),
        value=value,
        achievement_at=parse_timestamp(inner.get("achievementTimestamp")),
        expires_at=parse_timestamp(outer.get("expiresAt")),
        missed=missed,
    )


class GqlClient:
    def __init__(self, gql):
        self.gql = gql

    def _post(self, template, variables):
        payload = copy.deepcopy(template)
        payload["variables"] = variables
        parser = self.gql.parser
        return self.gql.post_gql_request_single(
            template["operationName"],
            payload,
            lambda response: parser.parse_base_response(response, True)[2],
        )

    def reward_list(self, channel_id):
        data = self._post(
            REWARD_LIST_OPERATION,
            {"channelID": channel_id, "shouldIncludeAllSuspendedStreaks": True},
        )
        return parse_reward_list(data)

    def stream_created_at(self, channel_id):
        data = self._post(STREAM_LIVE_OPERATION, {"id": channel_id})
        stream = ((data or {}).get("user") or {}).get("stream") or {}
        return parse_timestamp(stream.get("createdAt"))


@dataclass
class Track:
    login: str
    logical_start: float
    current_broadcast_id: str | None = None
    broadcast_ids: set = field(default_factory=set)
    last_seen: float = 0.0
    done: bool = False
    done_at: float | None = None
    gave_up: bool = False
    guard: bool = False
    baseline_value: int | None = None
    value: int | None = None
    expires_at: float | None = None
    checks: int = 0
    last_check_at: float = 0.0
    carried_minutes: float = 0.0
    last_stream_minutes: float = 0.0
    created_checked_for: str | None = None
    last_warning_at: float = 0.0
    slot_seconds: float = 0.0
    round_start_slot_seconds: float = 0.0
    retry_at: float | None = None
    rounds: int = 1
    round_watch_baseline: int | None = None
    slot_minutes_seen: float | None = None
    last_gave_up_check: float = 0.0
    stale_claim: bool = False
    base_gave_up: bool = False
    flag_unverified: bool = False
    check_running: bool = False
    seen_suspended: bool = False
    displaced: bool = False

    def watched_minutes(self):
        return self.carried_minutes + self.last_stream_minutes

    def round_slot_minutes(self):
        return max(0.0, self.slot_seconds - self.round_start_slot_seconds) / 60


class StreakState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.max_parallel = None
        self.lend_drop_slot = False
        self.min_gap_seconds = 1800
        self.length_order = None
        self.cache = None
        self.client = None
        self.twitch = None
        self.tracks = {}
        self.known_length = {}
        self.missed_logged = set()
        self.missed_path = None
        self.loan = None
        self.loan_cooldown_until = 0.0
        self.loan_exhausted = set()
        self.last_served = set()
        self.last_filled = set()
        self.startup_claims = set()
        self.last_apply_at = None
        self.medium_from = MEDIUM_FROM_DEFAULT
        self.high_from = HIGH_FROM_DEFAULT
        self.badge_tight = False
        self.tight_logged = set()
        self.background = False
        self.lock = threading.RLock()


STATE = StreakState()


def configure(
    max_parallel=None,
    min_gap_seconds=1800,
    requested_priority=None,
    cache=None,
    missed_path=None,
    known_length=None,
    lend_drop_slot=False,
    medium_from=MEDIUM_FROM_DEFAULT,
    high_from=HIGH_FROM_DEFAULT,
):
    STATE.reset()
    STATE.medium_from = max(1, int(medium_from))
    STATE.high_from = max(STATE.medium_from, int(high_from))
    STATE.max_parallel = max_parallel
    STATE.lend_drop_slot = bool(lend_drop_slot)
    STATE.min_gap_seconds = max(0, int(min_gap_seconds))
    for entry in list(requested_priority or []):
        if entry == Priority.STREAK_LENGTH_DESCENDING:
            STATE.length_order = "desc"
            break
        if entry == Priority.STREAK_LENGTH_ASCENDING:
            STATE.length_order = "asc"
            break
    STATE.cache = cache
    STATE.startup_claims = claimed_logins(cache)
    STATE.known_length = dict(known_length or {})
    STATE.missed_path = missed_path
    load_missed()
    STATE.configured = True


def claimed_logins(cache):
    """Channels the cache holds a claim for at start.

    Earlier versions also wrote a claim when the base gave up waiting, so such
    a claim is not proof of a credit. It is checked against Twitch once.
    """
    if cache is None:
        return set()
    try:
        with cache._lock:
            return {s.streamer_login for s in cache._sessions.values() if s.claimed}
    except Exception:
        return set()


def load_missed():
    if not STATE.missed_path:
        return
    try:
        with open(STATE.missed_path, "r", encoding="utf-8") as handle:
            STATE.missed_logged = set(json.load(handle))
    except (OSError, ValueError, TypeError):
        STATE.missed_logged = set()


def save_missed():
    if not STATE.missed_path:
        return
    try:
        os.makedirs(os.path.dirname(STATE.missed_path), exist_ok=True)
        with open(STATE.missed_path, "w", encoding="utf-8") as handle:
            json.dump(sorted(STATE.missed_logged), handle)
    except OSError:
        pass


def bind(twitch):
    if STATE.client is None and getattr(twitch, "gql", None) is not None:
        STATE.client = GqlClient(twitch.gql)
    STATE.twitch = twitch


def cache_sessions(login):
    cache = STATE.cache
    if cache is None:
        return []
    with cache._lock:
        return sorted(
            (s for s in cache._sessions.values() if s.streamer_login == login),
            key=lambda s: s.started_at,
        )


def merge_synthetic_sessions(login, real_broadcast_id):
    cache = STATE.cache
    if cache is None or is_synthetic_broadcast_id(real_broadcast_id):
        return 0
    merged = 0
    with cache._lock:
        real = cache._sessions.get(cache._key(login, real_broadcast_id))
        synthetic = [
            s
            for s in cache._sessions.values()
            if s.streamer_login == login and is_synthetic_broadcast_id(s.broadcast_id)
        ]
        if real is None or not synthetic:
            return 0
        for item in synthetic:
            if abs(item.started_at - real.started_at) > STATE.min_gap_seconds * 4:
                continue
            if item.claimed:
                real.claimed = True
                if real.claimed_at is None:
                    real.claimed_at = item.claimed_at or item.started_at
            real.started_at = min(real.started_at, item.started_at)
            del cache._sessions[item.key]
            merged += 1
        if merged:
            cache._save_locked()
    return merged


def chain_from_cache(login, now):
    sessions = cache_sessions(login)
    if not sessions:
        return None, False, None
    latest = sessions[-1]
    reference = latest.ended_at if latest.ended_at is not None else now
    if now - reference >= STATE.min_gap_seconds:
        return None, False, None
    start = latest.started_at
    claimed = latest.claimed
    for previous in reversed(sessions[:-1]):
        if previous.ended_at is None:
            gap = 0
        elif (
            getattr(previous, "ended_seen_live", False) is not True
            and not is_synthetic_broadcast_id(previous.broadcast_id)
        ):
            # An end that was only noticed (the next broadcast appeared) says
            # nothing about the real pause: it never joins two streams.
            break
        else:
            gap = start - previous.ended_at
        if gap >= STATE.min_gap_seconds:
            break
        start = min(start, previous.started_at)
        claimed = claimed or previous.claimed
    return start, claimed, reference


def new_track(streamer, now):
    start, claimed, seen = chain_from_cache(streamer.username, now)
    track = Track(
        login=streamer.username, logical_start=start if start is not None else now
    )
    track.last_seen = seen if seen is not None else now
    if claimed and streamer.username in STATE.startup_claims:
        # Not trusted after a start: one milestone check decides (an
        # achievement of this stream confirms it, otherwise watching goes on).
        STATE.startup_claims.discard(streamer.username)
        track.stale_claim = True
    elif claimed:
        track.done = True
        track.done_at = now
    return track


def went_online_since(streamer, track):
    """The channel came online after the track was last updated: after a long
    pause that always means a new stream, even if the object still carries the
    data of the previous one."""
    online_at = getattr(streamer, "online_at", None)
    if isinstance(online_at, bool) or not isinstance(online_at, (int, float)):
        return False
    return online_at > track.last_seen


def update(streamer, now=None):
    now = time.time() if now is None else now
    login = streamer.username
    stream = streamer.stream
    broadcast_id = getattr(stream, "broadcast_id", None)
    track = STATE.tracks.get(login)
    if track is None:
        track = new_track(streamer, now)
        STATE.tracks[login] = track
    elif (
        broadcast_id is not None
        and track.current_broadcast_id is not None
        and not is_synthetic_broadcast_id(track.current_broadcast_id)
        and now - track.last_seen >= STATE.min_gap_seconds
        and (
            str(broadcast_id) != track.current_broadcast_id
            or went_online_since(streamer, track)
        )
    ):
        warn_unconfirmed(track)
        track = Track(login=login, logical_start=now)
        STATE.tracks[login] = track
    if broadcast_id is not None:
        if (
            track.current_broadcast_id is not None
            and is_synthetic_broadcast_id(track.current_broadcast_id)
            and not is_synthetic_broadcast_id(broadcast_id)
        ):
            track.broadcast_ids.discard(track.current_broadcast_id)
        merge_synthetic_sessions(login, broadcast_id)
        track.current_broadcast_id = str(broadcast_id)
        track.broadcast_ids.add(str(broadcast_id))
    minutes = float(getattr(stream, "minute_watched", 0) or 0)
    if minutes < track.last_stream_minutes:
        track.carried_minutes += track.last_stream_minutes
    track.last_stream_minutes = minutes
    track.last_seen = now
    if not track.done and getattr(stream, "watch_streak_missing", True) is False:
        if verified_for(stream, track):
            mark_done(streamer, track, now, "Ereignis")
        elif getattr(stream, "watch_streak_stopped", False) is True:
            if not track.base_gave_up:
                # The base stopped waiting (watch_streak_max_minutes) without a
                # credit: that is giving up, not a confirmation.
                give_up(streamer, track, now)
        elif not track.flag_unverified:
            # The flag was cleared without a credit or a Twitch confirmation
            # (continuation of an earlier broadcast, a claim carried over from
            # the cache, a state reset): it proves nothing. The channel stays
            # pending and the milestone check decides.
            track.flag_unverified = True
            logger.debug(
                "Streak bei %s: Markierung ohne Gutschrift, Abfrage entscheidet",
                track.login,
            )
    elif (
        not track.done
        and track.gave_up
        and STATE.cache is not None
        and credited_in_cache(track)
    ):
        mark_done(streamer, track, now, "Gutschrift")
    return track


def verified_for(stream, track):
    """A real credit or a Twitch confirmation exists for this broadcast."""
    verified = getattr(stream, "watch_streak_verified_broadcast", None)
    if verified in (None, "") or not track.current_broadcast_id:
        return False
    return str(verified) == track.current_broadcast_id


def credited_in_cache(track):
    cache = STATE.cache
    if cache is None:
        # Nothing to verify against: trust the flag.
        return True
    if not track.current_broadcast_id:
        return False
    try:
        session = cache.get(track.login, track.current_broadcast_id)
    except Exception:
        return False
    return bool(session is not None and session.claimed)


def give_up(streamer, track, now):
    track.base_gave_up = True
    track.gave_up = True
    track.retry_at = now + RETRY_PAUSE_SECONDS
    track.last_gave_up_check = now
    logger.info(
        "Streak bei %s: Twitch hat nicht bestätigt, Platz wird freigegeben, "
        "neuer Versuch in %d Minuten",
        track.login,
        RETRY_PAUSE_SECONDS // 60,
    )


def warn_unconfirmed(track):
    if track.done:
        return
    logger.warning(
        "Streak bei %s: Stream beendet ohne bestätigte Gutschrift "
        "(Versuch %d, %.0f Minuten geschaut)",
        track.login,
        track.rounds,
        track.watched_minutes(),
    )


def mark_done(streamer, track, now, source, value=None):
    if track.done:
        return
    track.done = True
    track.done_at = now
    track.guard = False
    _clear_next_stream(track.login)
    try:
        streamer.stream.watch_streak_missing = False
    except AttributeError:
        pass
    cache = STATE.cache
    if cache is not None and track.current_broadcast_id:
        cache.mark_claimed(track.login, track.current_broadcast_id)
    shown = value if value is not None else track.value
    logger.info(
        "Streak bei %s bestätigt (%s%s)",
        track.login,
        f"Wert {shown}, " if shown is not None else "",
        source,
        extra={"emoji": ":fire:"},
    )


def warn_throttled(track, now, message, *args):
    if now - track.last_warning_at >= WARNING_THROTTLE_SECONDS:
        track.last_warning_at = now
        logger.warning(message, *args)


def check_due(track, now):
    if track.done or track.gave_up:
        return False
    if track.checks == 0:
        return True
    if now - track.last_check_at < CHECK_INTERVAL_SECONDS:
        return False
    return track.watched_minutes() >= FIRST_CHECK_WATCHED_MINUTES


CHECK_WORKERS = 2
_SLOTS = threading.BoundedSemaphore(CHECK_WORKERS)


def run_check(streamer, track, now):
    """Asks Twitch about the streak of a channel.  With ``STATE.background``
    (the miner) the requests run on a small pool of their own and only the
    result is taken over under the lock, so neither the minute watcher nor
    ``STATE.lock`` wait for the network; without it (tests, tools) the check
    runs right here."""

    client = STATE.client
    channel_id = getattr(streamer, "channel_id", None)
    if client is None or channel_id in (None, ""):
        return
    if track.check_running:
        return
    if STATE.background and not _SLOTS.acquire(blocking=False):
        # Both check slots are busy: the next round asks again.
        return
    track.last_check_at = now
    track.checks += 1
    broadcast_id = track.current_broadcast_id
    ask_created = bool(broadcast_id and track.created_checked_for != broadcast_id)
    if ask_created:
        track.created_checked_for = broadcast_id
    if not STATE.background:
        _check_job(streamer, track, now, client, channel_id, ask_created)
        return
    track.check_running = True

    def work():
        try:
            _check_job(streamer, track, now, client, channel_id, ask_created)
        finally:
            _SLOTS.release()

    try:
        threading.Thread(target=work, name="Streak check", daemon=True).start()
    except Exception:
        track.check_running = False
        _SLOTS.release()
        logger.debug("Streak-Abfrage nicht gestartet", exc_info=True)


def _check_job(streamer, track, now, client, channel_id, ask_created):
    """The requests (no lock) and then the evaluation (under the lock)."""

    created = None
    milestone = None
    failure = None
    try:
        if ask_created:
            try:
                created = client.stream_created_at(channel_id)
            except Exception as error:
                logger.debug("Streamstart von %s nicht abrufbar: %s", track.login, error)
        try:
            milestone = client.reward_list(channel_id)
        except Exception as error:
            failure = error
    finally:
        with STATE.lock:
            track.check_running = False
            try:
                _take_over(streamer, track, now, created, milestone, failure)
            except Exception:
                logger.debug("Streak-Abfrage: Auswertung fehlgeschlagen", exc_info=True)


def _take_over(streamer, track, now, created, milestone, failure):
    if created is not None and created < track.logical_start:
        track.logical_start = created
    if milestone is None:
        if failure is not None:
            warn_throttled(
                track, now, "Streak-Abfrage bei %s fehlgeschlagen: %s", track.login, failure
            )
        return
    track.value = milestone.value
    track.expires_at = milestone.expires_at
    if milestone.value is not None:
        STATE.known_length[track.login] = max(0, int(milestone.value))
    if milestone.state == "SUSPENDED":
        track.seen_suspended = True
    if milestone.value is not None:
        from TwitchChannelPointsMiner.eranio import streak_history

        streak_history.record(streamer, max(0, int(milestone.value)), now)
    if track.baseline_value is None:
        track.baseline_value = milestone.value or 0
    was_guard = track.guard or _next_stream_guard(track.login)
    report_missed(track, milestone, now)
    advanced = (
        milestone.achievement_at is not None
        and milestone.achievement_at >= track.logical_start
    ) or (milestone.value is not None and milestone.value > track.baseline_value)
    if milestone.state == "ACTIVE":
        # A suspended streak that is active again was guarded by this stream,
        # but only if it was seen suspended in this stream: active already at
        # the start (guarded by a clip or a VOD) proves nothing for it.
        advanced = advanced or (was_guard and track.seen_suspended)
        _clear_next_stream(track.login)
    if advanced:
        mark_done(streamer, track, now, "Twitch-Abfrage", milestone.value)


def _clear_next_stream(login):
    from TwitchChannelPointsMiner.eranio import streak_guard

    streak_guard.clear_next_stream(login)


def report_missed(track, milestone, now):
    guard = False
    for missed in milestone.missed:
        if missed.state != "SUSPENDED":
            continue
        if missed.expires_at is not None and missed.expires_at <= now:
            continue
        guard = True
        key = f"{track.login}|{missed.started_at}|{missed.ended_at}"
        if key in STATE.missed_logged:
            continue
        STATE.missed_logged.add(key)
        save_missed()
        logger.warning(
            "Streak bei %s (%s) ausgesetzt, verpasster Stream %s-%s, retten bis %s: "
            "Clip, VOD oder Stream ansehen",
            track.login,
            milestone.value if milestone.value is not None else 0,
            format_local(missed.started_at) if missed.started_at else "?",
            format_local(missed.ended_at) if missed.ended_at else "?",
            format_local(missed.expires_at) if missed.expires_at else "?",
        )
    track.guard = guard and not track.done


def retry_if_due(track, now):
    if not track.gave_up or track.done or track.retry_at is None:
        return
    if now < track.retry_at:
        return
    track.gave_up = False
    track.retry_at = None
    track.round_start_slot_seconds = track.slot_seconds
    track.round_watch_baseline = None
    track.checks = 0
    track.rounds += 1
    logger.info(
        "Streak bei %s: neuer Versuch %d, Stream läuft noch",
        track.login,
        track.rounds,
    )


def watch_point_count(streamer):
    history = getattr(streamer, "history", None)
    if not isinstance(history, dict):
        return 0
    entry = history.get("WATCH") or {}
    try:
        return int(entry.get("counter", 0) or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def end_round(track, now, reason, pause_seconds):
    track.gave_up = True
    if track.rounds >= MAX_ROUNDS:
        track.retry_at = now + LATE_RETRY_PAUSE_SECONDS
        logger.info(
            "Streak bei %s %s, nach %d Versuchen, weiterer Versuch in %d Minuten "
            "solange der Stream läuft",
            track.login,
            reason,
            track.rounds,
            LATE_RETRY_PAUSE_SECONDS // 60,
        )
        return
    track.retry_at = now + pause_seconds
    logger.info(
        "Streak bei %s %s aufgegeben, Platz wird freigegeben, "
        "Versuch %d von %d in %d Minuten",
        track.login,
        reason,
        track.rounds + 1,
        MAX_ROUNDS,
        pause_seconds // 60,
    )


def refresh(streamer, now):
    track = update(streamer, now)
    retry_if_due(track, now)
    if track.gave_up and not track.done:
        if now - track.last_gave_up_check >= GAVE_UP_CHECK_SECONDS:
            track.last_gave_up_check = now
            run_check(streamer, track, now)
    if track.done or track.gave_up:
        return track
    if track.round_watch_baseline is None:
        track.round_watch_baseline = watch_point_count(streamer)
    if check_due(track, now):
        run_check(streamer, track, now)
    if track.done or track.gave_up:
        return track
    if (
        track.round_slot_minutes() >= NO_POINTS_MINUTES
        and watch_point_count(streamer) <= track.round_watch_baseline
    ):
        end_round(
            track,
            now,
            f"nach {NO_POINTS_MINUTES} Minuten ohne Zuschau-Punkte",
            NO_POINTS_PAUSE_SECONDS,
        )
    elif track.round_slot_minutes() >= GIVE_UP_WATCHED_MINUTES:
        end_round(
            track,
            now,
            f"nach {GIVE_UP_WATCHED_MINUTES} Minuten ohne Bestätigung",
            RETRY_PAUSE_SECONDS,
        )
    return track


def is_sticky(login, track):
    return (
        track is not None
        and login in STATE.last_served
        and not track.done
        and not track.gave_up
        and track.round_slot_minutes() < STICKY_SLOT_MINUTES
    )


def count_slot_time(snapshot, now):
    last = STATE.last_apply_at
    STATE.last_apply_at = now
    if last is None or not STATE.last_served:
        return
    step = min(max(0.0, now - last), SLOT_STEP_MAX_SECONDS)
    if step <= 0:
        return
    by_login = {getattr(s, "username", None): s for s in snapshot}
    for login in STATE.last_served:
        track = STATE.tracks.get(login)
        if track is None:
            continue
        streamer = by_login.get(login)
        minutes = getattr(getattr(streamer, "stream", None), "minute_watched", None)
        if minutes is not None:
            # Only time in which a minute-watched report was accepted counts;
            # errors or a jam must not use up the round.
            if track.slot_minutes_seen is not None and minutes == track.slot_minutes_seen:
                continue
            track.slot_minutes_seen = minutes
        track.slot_seconds += step


def wants_segments(streamer):
    return STATE.configured is True


def streak_enabled(streamer):
    settings = getattr(streamer, "settings", None)
    return getattr(settings, "watch_streak", False) is True


def is_pending(streamer, now=None):
    if not STATE.configured:
        return None
    if not streak_enabled(streamer) or getattr(streamer, "is_online", True) is False:
        return False
    with STATE.lock:
        now = time.time() if now is None else now
        track = update(streamer, now)
        retry_if_due(track, now)
        return not track.done and not track.gave_up


def streak_value(login, track):
    if track is not None and track.value is not None:
        return track.value
    return STATE.known_length.get(login)


def tier_of(value):
    """0 = high, 1 = medium, 2 = small or unknown."""
    if value is None or STATE.length_order == "asc":
        # "Shortest first" is an explicit choice of the user: no stages then.
        return 2
    if value >= STATE.high_from:
        return 0
    if value >= STATE.medium_from:
        return 1
    return 2


def ordering_key(snapshot, index, base_rank, now):
    login = snapshot[index].username
    track = STATE.tracks.get(login)
    expires = track.expires_at if track is not None else None
    urgent = expires is not None and expires - now <= URGENT_EXPIRY_SECONDS
    value = streak_value(login, track)
    if STATE.length_order == "asc":
        length_key = (value in (None, 0), value or 0)
    else:
        # Default and "desc": a longer streak is worth more, so it goes first.
        length_key = (value in (None, 0), -(value or 0))
    guard = (track is not None and track.guard) or _next_stream_guard(login)
    sticky = is_sticky(login, track)
    tier = tier_of(value)
    if sticky and tier == 2 and (
        track.displaced or track.round_slot_minutes() >= TAKE_OVER_MAX_MINUTES
    ):
        # A small streak that has run a while is only taken over by a high
        # one; one that was taken over before is not moved again by medium ones.
        tier = 1
    return (
        tier,
        0 if sticky else 1,
        0 if guard else 1,
        0 if urgent else 1,
        live_age_key(snapshot[index], track, now),
        length_key,
        base_rank,
    )


def live_age_key(streamer, track, now):
    """Channels that have been live for a long time first (the stream may end
    soon), the longest live first; all others keep their place."""
    started = getattr(streamer, "online_at", 0) or 0
    if not started and track is not None:
        started = track.logical_start or 0
    age = now - started if started else 0
    if age >= LONG_LIVE_SECONDS:
        return (0, -age)
    return (1, 0)


def _next_stream_guard(login):
    """A channel marked "protected only in the next stream" (streak_guard)."""
    from TwitchChannelPointsMiner.eranio import streak_guard

    return streak_guard.wants_next_stream(login)


def pending_order(snapshot, candidate_indexes, now):
    pending = []
    for rank, index in enumerate(candidate_indexes):
        streamer = snapshot[index]
        if (
            not streak_enabled(streamer)
            or getattr(streamer, "is_online", True) is False
        ):
            continue
        track = refresh(streamer, now)
        if not track.done and not track.gave_up:
            pending.append((index, rank))
    pending.sort(key=lambda item: ordering_key(snapshot, item[0], item[1], now))
    return [index for index, _ in pending]


def loan_info():
    loan = STATE.loan
    return LoanInfo(
        active=loan is not None,
        login=loan.login if loan else None,
        started_at=loan.started_at if loan else None,
        expires_at=loan.expires_at if loan else None,
        max_seconds=LOAN_MAX_SECONDS,
        cooldown_until=STATE.loan_cooldown_until,
    )


def loan_key(login):
    track = STATE.tracks.get(login)
    start = track.logical_start if track is not None else 0
    return f"{login}|{start}"


def end_loan(now):
    STATE.loan = None
    STATE.loan_cooldown_until = now + LOAN_COOLDOWN_SECONDS


def update_loan(snapshot, pending, unserved, drop_available, now):
    pending_logins = {snapshot[i].username for i in pending}
    loan = STATE.loan
    if loan is not None:
        if loan.login not in pending_logins:
            end_loan(now)
        elif now >= loan.expires_at:
            STATE.loan_exhausted.add(loan_key(loan.login))
            logger.info(
                "Leihgabe des Drop-Platzes an %s nach %d Minuten beendet",
                loan.login,
                LOAN_MAX_SECONDS // 60,
            )
            end_loan(now)
    if (
        STATE.loan is None
        and unserved
        and drop_available
        and now >= STATE.loan_cooldown_until
    ):
        for index in unserved:
            login = snapshot[index].username
            if loan_key(login) in STATE.loan_exhausted:
                continue
            STATE.loan = LoanState(login=login, started_at=now)
            break
    return STATE.loan


def wants_drop_slot(snapshot, unserved, now=None):
    now = time.time() if now is None else now
    if STATE.loan is not None:
        return True
    if now < STATE.loan_cooldown_until:
        return False
    return any(
        loan_key(snapshot[i].username) not in STATE.loan_exhausted for i in unserved
    )


def badge_heal_mode():
    try:
        from TwitchChannelPointsMiner.eranio import badge_heal

        return badge_heal.mode()
    except Exception:
        return None


def badge_slot_locked():
    try:
        from TwitchChannelPointsMiner.eranio import drops

        return drops.badge_slot_locked()
    except Exception:
        return False


def apply(
    twitch,
    snapshot,
    watching,
    streamers_index,
    priority,
    streams_watched,
    is_drop_stream,
    now=None,
    fillers=None,
):
    watching = list(watching)
    STATE.last_filled = set()
    if not STATE.configured or Priority.STREAK not in (priority or []):
        return watching
    now = time.time() if now is None else now
    bind(twitch)
    with STATE.lock:
        count_slot_time(snapshot, now)
        candidates = list(streamers_index)
        for index, streamer in enumerate(snapshot):
            if (
                index not in candidates
                and getattr(streamer, "is_online", False) is True
                and streak_enabled(streamer)
            ):
                update(streamer, now)
        drop_holders = [index for index in watching if is_drop_stream(index)]
        badge_locked = bool(drop_holders) and badge_slot_locked()
        if badge_locked and STATE.loan is not None:
            end_loan(now)
        pending = [
            index
            for index in pending_order(snapshot, candidates, now)
            if index not in drop_holders
        ]
        pending_set = set(pending)
        heal = badge_heal_mode()
        if heal == "single" and drop_holders:
            STATE.last_served = set()
            return drop_holders[:1]
        if heal == "pause" and pending:
            during_break = pending
            if STATE.badge_tight:
                during_break = [
                    i
                    for i in pending
                    if tier_of(streak_value(snapshot[i].username, STATE.tracks.get(snapshot[i].username)))
                    < 2
                ]
            during_break = during_break[:2]
            STATE.last_served = {snapshot[i].username for i in during_break}
            return during_break
        if STATE.max_parallel is None:
            streak_slots = max(0, streams_watched - len(drop_holders))
        else:
            streak_slots = STATE.max_parallel
        served = pending[:streak_slots]
        unserved = pending[streak_slots:]
        mark_displaced(snapshot, served, now)
        loan = update_loan(
            snapshot,
            pending,
            unserved,
            bool(drop_holders) and STATE.lend_drop_slot and not badge_locked,
            now,
        )
        lent = []
        if loan is not None and drop_holders:
            loan_index = next(
                (i for i in unserved if snapshot[i].username == loan.login), None
            )
            if loan_index is not None:
                served.append(loan_index)
                lent = drop_holders[:1]
                drop_holders = drop_holders[1:]
        if badge_locked:
            served = served[: max(0, BADGE_SLOT_LIMIT - len(drop_holders))]
            streams_watched = min(streams_watched, BADGE_SLOT_LIMIT)
        served_set = set(served)
        kept_drops = [i for i in drop_holders if i not in served_set]
        others = [
            i
            for i in watching
            if i not in served_set
            and i not in kept_drops
            and i not in lent
            and i not in pending_set
        ]
        limit = streams_watched
        if STATE.max_parallel is not None:
            limit = max(streams_watched, len(served) + len(kept_drops))
        room = max(0, limit - len(served) - len(kept_drops))
        STATE.last_served = {snapshot[i].username for i in served}
        result = served + kept_drops + others[:room]
        if fillers:
            result = fill_free_slots(
                snapshot, result, fillers, pending_set, streams_watched
            )
        return result


def mark_displaced(snapshot, served, now):
    """A place that was served last round and is given to a channel with a
    higher streak is noted once; the channel comes back when places free up
    and its watched minutes stay counted."""
    tiers = {
        snapshot[i].username: tier_of(
            streak_value(snapshot[i].username, STATE.tracks.get(snapshot[i].username))
        )
        for i in served
    }
    if not tiers:
        return
    best = min(tiers.values())
    for login in STATE.last_served:
        track = STATE.tracks.get(login)
        if (
            track is None
            or login in tiers
            or track.done
            or track.gave_up
            or track.displaced
        ):
            continue
        own = tier_of(streak_value(login, track))
        if own > best:
            track.displaced = True
            logger.info(
                "Streak bei %s (%s) wartet, ein Kanal mit höherer Serie geht vor",
                login,
                streak_value(login, track) if streak_value(login, track) is not None else "?",
            )


@dataclass
class PauseSituation:
    open: bool = False
    urgent: bool = False
    due: bool = False
    high: bool = False
    tight: bool = False


def badge_is_tight(flag):
    if flag is None:
        return False
    if getattr(flag, "tight", False) is True:
        return True
    buffer = getattr(flag, "buffer", None)
    return buffer is not None and buffer < BREAK_SECONDS / 60


def pause_situation(streamers, pick_login, now, flag=None, view_name=None):
    """What the open streaks ask of a channel badge that is watched alone:
    whether a break is due now (a high one at once, a medium one after 15
    minutes of live time, small ones or ones about to expire later and then
    together), and whether the badge is so tight that only streaks from
    ``medium_from`` may break it."""
    result = PauseSituation()
    tight = badge_is_tight(flag)
    STATE.badge_tight = tight
    if not STATE.configured:
        return result
    online = {
        getattr(s, "username", ""): s
        for s in streamers or []
        if getattr(s, "is_online", False) is True and streak_enabled(s)
    }
    held_back = []
    for login, streamer in online.items():
        track = STATE.tracks.get(login)
        if track is None or login == pick_login or track.done or track.gave_up:
            continue
        value = streak_value(login, track)
        tier = tier_of(value)
        if tight and tier == 2:
            held_back.append(login)
            continue
        urgent = (
            track.expires_at is not None
            and track.expires_at - now <= URGENT_EXPIRY_SECONDS
        )
        # After a restart "online_at" is only the moment the miner noticed the
        # channel; the start of the stream may be hours earlier.
        starts = [
            value
            for value in (getattr(streamer, "online_at", 0), track.logical_start)
            if isinstance(value, (int, float)) and value > 0
        ]
        started = min(starts) if starts else now
        age = now - started
        if tier == 0 or tight:
            wait = 0
        elif tier == 1 or urgent:
            wait = MEDIUM_WAIT_SECONDS
        else:
            wait = SMALL_WAIT_SECONDS
        result.open = True
        result.urgent = result.urgent or urgent
        if age >= wait:
            result.due = True
        if tier == 0:
            result.high = True
    result.tight = tight
    if tight and held_back and view_name not in STATE.tight_logged:
        STATE.tight_logged.add(view_name)
        logger.info(
            "Kanal-Abzeichen %s ist zeitlich knapp: nur Streaks ab %d unterbrechen es, "
            "kleinere warten (%s)",
            view_name or "",
            STATE.medium_from,
            ", ".join(sorted(held_back)),
        )
    return result


def fill_free_slots(snapshot, result, fillers, pending_set, streams_watched):
    # Free places are never left empty while another channel could earn
    # points: normal channels first, waiting streak channels that are not
    # served (the streak count stays limited to the served ones) last.
    result = list(result)
    taken = set(result)
    room = streams_watched - len(result)
    if room <= 0:
        return result
    ordered = [i for i in fillers if i not in pending_set] + [
        i for i in fillers if i in pending_set
    ]
    for index in ordered:
        if room <= 0:
            break
        if index in taken:
            continue
        result.append(index)
        taken.add(index)
        STATE.last_filled.add(snapshot[index].username)
        room -= 1
    return result

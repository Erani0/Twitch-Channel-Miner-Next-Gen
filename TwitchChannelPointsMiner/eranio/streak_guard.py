"""Protection of broken watch streaks.

Twitch keeps a broken watch streak open for 24 hours. In that time it counts
a clip (a few seconds of playback) or a VOD (five minutes of playback) of the
missed broadcast, or watching the next live stream. This module does the clip
and VOD part by itself:

1. Candidates: the notifications of the account (type "WatchStreakRescue")
   and channels marked "protect only in the next stream".
2. For each candidate the RewardList says whether the streak is suspended and
   which broadcast was missed; RecoveryContentByChannel lists the clips and
   VODs Twitch accepts for it.
3. A clip is played the way the web page does (view count, video_init,
   video-play, n_second_play, clips_minute_watched), a VOD with five
   minute-watched events. RewardList decides whether it worked.
4. Without clip or VOD (or when the attempt failed) the channel is marked and
   gets priority in the watch streak ordering when it goes live next
   (``wants_next_stream``, used by ``streak.ordering_key``).

Everything runs in its own thread with its own time budget; the minute
watcher is never involved. Switch: ``streak_guard`` (default on).
"""

import base64
import copy
import gzip
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

from TwitchChannelPointsMiner.constants import GQLOperations
from TwitchChannelPointsMiner.eranio import streak

logger = logging.getLogger(__name__)

ENV_SWITCH = "ERANIO_STREAK_GUARD"

NOTIFICATIONS_OPERATION = {
    "operationName": "OnsiteNotifications_ListNotifications",
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "5d333ee2d2c7746cb9551f4829e31ac3218ca19c63539169acbfeabea14f3fe3",
        }
    },
}
RECOVERY_OPERATION = {
    "operationName": "RecoveryContentByChannel",
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "8d710616d9f33d04ec0ee7f1177c39a29d879f05b515ea9a71622ebe3fe87a51",
        }
    },
}
CLIP_VIEW_OPERATION = {
    "operationName": "incrementClipViewCount",
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "6b2f169f994f2b93ff68774f6928de66a1e8cdb70a42f4af3a5a1ecc68ee759b",
        }
    },
}
VIEWED_VIDEO_OPERATION = {
    "operationName": "updateUserViewedVideo",
    "extensions": {
        "persistedQuery": {
            "version": 1,
            "sha256Hash": "bb58b1bd08a4ca0c61f2b8d323381a5f4cd39d763da8698f680ef1dfaea89ca1",
        }
    },
}

CONTENT = "recovering_watch_streaks_recovered_streak_new"
MEDIUM = "notification_center"
GUARD_DESTINATION = "WatchStreakRescue"

FIRST_DELAY_SECONDS = 120
INTERVAL_SECONDS = 15 * 60
ROUND_BUDGET_SECONDS = 25 * 60
MAX_CANDIDATES = 10
RECOVERY_BATCH = 10
NOTIFICATION_LIMIT = 40
MIN_VOD_SECONDS = 330
VOD_MINUTES = 5
CLIP_SECONDS = 12
VOD_SECONDS = 290
VERIFY_PAUSE_SECONDS = 4
EXTRA_MINUTE_SECONDS = 60


@dataclass
class Notice:
    login: str
    channel_id: str | None
    created_at: float | None


@dataclass
class Clip:
    id: str
    slug: str
    broadcast_id: str | None


@dataclass
class Video:
    id: str
    length_seconds: int
    broadcast_id: str | None


@dataclass
class Content:
    clips: list = field(default_factory=list)
    videos: list = field(default_factory=list)


class GuardState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.lock = threading.RLock()
        self.round_lock = threading.Lock()
        self.next_stream = {}
        self.tried = {}
        self.reported = {}
        self.errors = {}
        self.path = None
        self.thread = None
        self.stop = threading.Event()
        self.sleep = None
        self.miner = None


STATE = GuardState()


# -- switch and state file ---------------------------------------------------------
def enabled():
    env = os.environ.get(ENV_SWITCH) or os.environ.get("ERANIO_STREAK_RESCUE")
    if env:
        return env.strip().lower() in ("1", "true", "yes", "on")
    from TwitchChannelPointsMiner.eranio import config_file

    try:
        value = config_file.runtime_eranio_options().get("streak_guard")
    except Exception:
        value = None
    return value if isinstance(value, bool) else True


def adopt_legacy_state(path, legacy_path):
    try:
        if os.path.exists(legacy_path) and not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.replace(legacy_path, path)
    except OSError:
        logger.debug("Streak-Schutz: alte Zustandsdatei nicht übernommen", exc_info=True)


def configure(path=None):
    STATE.next_stream = {}
    STATE.tried = {}
    STATE.reported = {}
    STATE.errors = {}
    STATE.path = path
    _load()


def _load():
    if not STATE.path:
        return
    try:
        with open(STATE.path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(data, dict):
        return
    next_stream = data.get("next")
    if isinstance(next_stream, dict):
        for login, entry in next_stream.items():
            if isinstance(entry, dict):
                STATE.next_stream[str(login)] = {
                    "channel_id": entry.get("channel_id"),
                    "expires_at": entry.get("expires_at"),
                }
    tried = data.get("tried")
    now = time.time()
    if isinstance(tried, dict):
        STATE.tried = {
            str(key): float(value) if isinstance(value, (int, float)) else now
            for key, value in tried.items()
        }
    elif isinstance(tried, list):
        # Older state file: a plain list without times.
        STATE.tried = {str(item): now for item in tried}


TRIED_LIMIT = 300
REPORTED_LIMIT = 500
MAX_ATTEMPT_ERRORS = 2


def _newest(entries, limit):
    """The ``limit`` entries (key -> time) with the latest times."""
    ordered = sorted(entries.items(), key=lambda item: item[1])
    return dict(ordered[-limit:])


def _remember(entries, key, limit):
    """Stores a key with the current time and drops the oldest ones."""
    entries[key] = time.time()
    if len(entries) > limit * 2:
        kept = _newest(entries, limit)
        entries.clear()
        entries.update(kept)


def _save():
    if not STATE.path:
        return
    try:
        os.makedirs(os.path.dirname(STATE.path), exist_ok=True)
        tmp = f"{STATE.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(
                {"next": STATE.next_stream, "tried": _newest(STATE.tried, TRIED_LIMIT)},
                handle,
            )
        os.replace(tmp, STATE.path)
    except OSError:
        logger.debug("Streak-Schutz: Zustand nicht gespeichert", exc_info=True)


def wants_next_stream(login, now=None):
    """The channel was marked "protect only in the next stream" and its
    24 hour window is still open."""
    entry = STATE.next_stream.get(login)
    if entry is None:
        return False
    expires = entry.get("expires_at")
    now = time.time() if now is None else now
    if isinstance(expires, (int, float)) and expires <= now:
        return False
    return True


def mark_next_stream(login, channel_id, expires_at):
    with STATE.lock:
        known = login in STATE.next_stream
        STATE.next_stream[login] = {"channel_id": channel_id, "expires_at": expires_at}
        _save()
    return not known


def clear_next_stream(login):
    with STATE.lock:
        if STATE.next_stream.pop(login, None) is not None:
            _save()
            return True
    return False


# -- requests ------------------------------------------------------------------------
def _slug_from_url(url):
    match = re.search(r"/save-streak/([A-Za-z0-9_]+)", str(url or ""))
    return match.group(1).lower() if match else None


def parse_notices(data):
    """The watch streak protection notices of a ListNotifications answer."""
    edges = (
        (((data or {}).get("currentUser") or {}).get("notifications") or {}).get(
            "edges"
        )
        or []
    )
    notices = []
    for edge in edges:
        node = (edge or {}).get("node") or {}
        if node.get("destinationType") != GUARD_DESTINATION:
            continue
        login = None
        for action in node.get("actions") or []:
            login = _slug_from_url((action or {}).get("url"))
            if login:
                break
        if not login:
            continue
        extra = node.get("extra") or {}
        channel_id = extra.get("id")
        notices.append(
            Notice(
                login=login,
                channel_id=str(channel_id) if channel_id else None,
                created_at=streak.parse_timestamp(node.get("createdAt")),
            )
        )
    return notices


def parse_recovery(data):
    """``{login: Content}`` of a RecoveryContentByChannel answer."""
    result = {}
    for user in (data or {}).get("users") or []:
        if not isinstance(user, dict) or not user.get("login"):
            continue
        content = Content()
        for edge in ((user.get("clips") or {}).get("edges")) or []:
            node = (edge or {}).get("node") or {}
            if node.get("id") and node.get("slug"):
                content.clips.append(
                    Clip(
                        id=str(node["id"]),
                        slug=str(node["slug"]),
                        broadcast_id=_broadcast_id(node),
                    )
                )
        for edge in ((user.get("videos") or {}).get("edges")) or []:
            node = (edge or {}).get("node") or {}
            if node.get("id"):
                try:
                    length = int(node.get("lengthSeconds") or 0)
                except (TypeError, ValueError):
                    length = 0
                content.videos.append(
                    Video(
                        id=str(node["id"]),
                        length_seconds=length,
                        broadcast_id=_broadcast_id(node),
                    )
                )
        result[str(user["login"]).lower()] = content
    return result


def _broadcast_id(node):
    identifier = node.get("broadcastIdentifier") or {}
    value = identifier.get("id")
    return str(value) if value else None


def pick_content(content, broadcast_ids):
    """Clips and VODs usable for the missed broadcast: when Twitch named the
    broadcast only content of it counts, a VOD must be long enough for five
    minutes of playback. Clips come first."""

    def fits(broadcast_id):
        return not broadcast_ids or broadcast_id in broadcast_ids

    clips = [c for c in content.clips if fits(c.broadcast_id)]
    videos = [
        v
        for v in content.videos
        if fits(v.broadcast_id) and v.length_seconds >= MIN_VOD_SECONDS
    ]
    return clips, videos


class GuardClient:
    def __init__(self, gql, user_id):
        self.gql = gql
        self.user_id = user_id
        self.base = streak.GqlClient(gql)

    def notices(self):
        data = self.base._post(
            NOTIFICATIONS_OPERATION,
            {
                "shouldLoadLastBroadcast": False,
                "limit": NOTIFICATION_LIMIT,
                "cursor": "",
                "language": "en",
                "displayType": "VIEWER",
            },
        )
        return parse_notices(data)

    def recovery(self, logins):
        data = self.base._post(
            RECOVERY_OPERATION,
            {
                "clipCriteria": {"filter": "LAST_DAY"},
                "clipLimit": 20,
                "includeClips": True,
                "logins": list(logins),
                "vodLimit": 10,
                "vodType": "ARCHIVE",
            },
        )
        return parse_recovery(data)

    def reward_list(self, channel_id):
        return self.base.reward_list(channel_id)

    def count_clip_view(self, slug):
        self.base._post(CLIP_VIEW_OPERATION, {"input": {"slug": slug}})

    def viewed_video(self, video_id, position):
        self.base._post(
            VIEWED_VIDEO_OPERATION,
            {
                "input": {
                    "userID": str(self.user_id()),
                    "position": int(position),
                    "videoID": str(video_id),
                    "videoType": "VOD",
                }
            },
        )

    def send_events(self, events):
        """One SendEvents mutation; True when Twitch answered 204."""
        data = base64.b64encode(
            gzip.compress(json.dumps(events, separators=(",", ":")).encode("utf-8"))
        )
        request = copy.deepcopy(GQLOperations.SendSpadeEvents)
        request["variables"] = {
            "input": {
                "data": data.decode("ascii"),
                "repository": "twilight",
                "encoding": "GZIP_B64",
            }
        }
        response = self.gql.send_spade_events(request)
        if not isinstance(response, dict) or response.get("errors"):
            return False
        result = (response.get("data") or {}).get("sendSpadeEvents")
        return isinstance(result, dict) and result.get("statusCode") == 204


# -- events ---------------------------------------------------------------------------
class Playback:
    """The identity of one playback and its events."""

    def __init__(self, client, login, channel_id, kind, content_id, slug=None):
        self.client = client
        self.login = login
        self.channel_id = str(channel_id)
        self.kind = kind
        self.content_id = str(content_id)
        self.slug = slug
        self.session = uuid.uuid4().hex
        self.started = time.time()

    def event(self, name, minutes=0, offset=None, extra=None):
        clip = self.kind == "clip"
        properties = {
            "channel": self.login,
            "channel_id": self.channel_id,
            "content": CONTENT,
            "medium": MEDIUM,
            "is_following": False,
            "is_live": False,
            "live": False,
            "backend": "mediaplayer",
            "platform": "web",
            "client_app": "twilight",
            "logged_in": True,
            "user_id": str(self.client.user_id()),
            "play_session_id": self.session,
            "vod_type": "clip" if clip else "archive",
            "vod_id": self.content_id,
            "content_mode": "clip" if clip else "vod",
            "location": "clip_feed" if clip else "vod",
            "player": "clips-viewing" if clip else "site",
            "quality": "auto",
            "minutes_logged": minutes,
            "time": round(time.time(), 3),
        }
        if clip:
            properties["clip_slug"] = self.slug
        if offset is not None:
            properties["player_position"] = round(offset, 3)
            properties["vod_timestamp"] = round(offset, 3)
            properties["seconds_offset"] = round(offset, 3)
        if extra:
            properties.update(extra)
        return {"event": name, "properties": properties}

    def send(self, name, minutes=0, offset=None, extra=None):
        return self.client.send_events([self.event(name, minutes, offset, extra)])


def _sleep(seconds):
    """Waits; False when the miner is stopping."""
    custom = STATE.sleep
    if custom is not None:
        return custom(seconds) is not False
    return not STATE.stop.wait(seconds)


def play_clip(client, login, channel_id, clip):
    """Plays one clip the way the web page does. True when Twitch accepted
    the events that carry the credit."""
    play = Playback(client, login, channel_id, "clip", clip.id, clip.slug)
    accepted = play.send("video_init")
    try:
        client.count_clip_view(clip.slug)
    except Exception as error:
        logger.debug("Klick-Zähler für %s nicht gesendet: %s", login, error)
    if not _sleep(1.0):
        return False
    accepted = play.send("video-play", extra={"discovery_surface": "save_streak"}) and accepted
    if not _sleep(5.2):
        return False
    accepted = play.send("n_second_play") and accepted
    if not _sleep(4.8):
        return False
    play.send("clips_minute_watched", minutes=1, offset=10.0)
    play.send("n_second_play", minutes=1)
    _sleep(1.0)
    play.send("video_end")
    return accepted


def play_vod(client, login, channel_id, video, verify):
    """Plays a VOD as a viewer would: init, play, 5 s and 15 s markers, one
    minute-watched event per minute and the position updates every 20 s.
    ``verify()`` is asked after the fifth minute; when the streak is not
    active yet one more minute is added. Returns ``verify``'s last answer."""
    play = Playback(client, login, channel_id, "vod", video.id)
    timeline = [(0.0, "init"), (2.4, "play"), (7.5, "second"), (17.5, "second")]
    for minute in range(1, VOD_MINUTES + 1):
        timeline.append((44.6 + 60 * (minute - 1), ("minute", minute)))
    step = 20.0
    while step < VOD_SECONDS:
        timeline.append((step, "position"))
        step += 20.0
    timeline.sort(key=lambda item: item[0])
    sent = 0.0
    for at, what in timeline:
        if not _sleep(max(0.0, at - sent)):
            return False
        sent = at
        try:
            if what == "init":
                play.send("video_init")
            elif what == "play":
                play.send("video-play", offset=0.0)
            elif what == "second":
                play.send("n_second_play", offset=at - 2.4)
            elif what == "position":
                client.viewed_video(video.id, at - 2.4)
            else:
                play.send("minute-watched", minutes=what[1], offset=at - 2.4)
        except Exception as error:
            logger.debug("Streak-Schutz %s: Ereignis nicht gesendet: %s", login, error)
    if not _sleep(VERIFY_PAUSE_SECONDS):
        return False
    if verify():
        play.send("video_end", minutes=VOD_MINUTES)
        return True
    if not _sleep(EXTRA_MINUTE_SECONDS):
        return False
    try:
        play.send(
            "minute-watched",
            minutes=VOD_MINUTES + 1,
            offset=sent + EXTRA_MINUTE_SECONDS - 2.4,
        )
    except Exception as error:
        logger.debug("Streak-Schutz %s: Ereignis nicht gesendet: %s", login, error)
    if not _sleep(VERIFY_PAUSE_SECONDS):
        return False
    result = verify()
    play.send("video_end", minutes=VOD_MINUTES + 1)
    return result


# -- one round ------------------------------------------------------------------------
@dataclass
class Job:
    login: str
    channel_id: str
    value: int | None
    expires_at: float | None
    key: str
    broadcast_ids: tuple


def _open_missed(milestone, now):
    return [
        m
        for m in milestone.missed
        if m.state == "SUSPENDED" and (m.expires_at is None or m.expires_at > now)
    ]


def make_job(login, channel_id, milestone, missed):
    first = missed[0]
    ids = tuple(i for m in missed for i in m.broadcast_ids)
    expiry = min(
        (m.expires_at for m in missed if m.expires_at is not None), default=None
    )
    return Job(
        login=login,
        channel_id=str(channel_id),
        value=milestone.value,
        expires_at=expiry if expiry is not None else milestone.expires_at,
        key=f"{login}|{int(first.started_at or 0)}",
        broadcast_ids=ids,
    )


def collect_jobs(client, candidates, now):
    """The candidates whose streak is suspended with an open window and that
    were not tried for this missed stream yet."""
    jobs = []
    for login, channel_id in list(candidates.items())[:MAX_CANDIDATES]:
        try:
            milestone = client.reward_list(channel_id)
        except Exception as error:
            logger.debug("Streak-Schutz %s: Abfrage fehlgeschlagen: %s", login, error)
            continue
        if milestone.state == "ACTIVE":
            if clear_next_stream(login):
                logger.info(
                    "Streak bei %s ist wieder aktiv (Wert %s), Schutz vermerkt",
                    login,
                    milestone.value if milestone.value is not None else "?",
                )
            continue
        missed = _open_missed(milestone, now)
        if milestone.state != "SUSPENDED" or not missed:
            continue
        job = make_job(login, channel_id, milestone, missed)
        if job.key in STATE.tried:
            continue
        jobs.append(job)
    jobs.sort(key=lambda job: job.expires_at if job.expires_at is not None else 1e18)
    return jobs


def _candidates(client, now):
    found = {}
    try:
        for notice in client.notices():
            if not notice.channel_id:
                continue
            if notice.created_at is not None and now - notice.created_at > 26 * 3600:
                continue
            found.setdefault(notice.login, notice.channel_id)
    except Exception as error:
        logger.debug("Streak-Schutz: Benachrichtigungen nicht lesbar: %s", error)
    for login, entry in list(STATE.next_stream.items()):
        if wants_next_stream(login, now) and entry.get("channel_id"):
            found.setdefault(login, str(entry["channel_id"]))
        elif not wants_next_stream(login, now):
            clear_next_stream(login)
            _lost(login, entry)
    return found


def _berlin(timestamp):
    if not timestamp:
        return "?"
    from TwitchChannelPointsMiner.eranio import notify

    return notify._local(timestamp)


def _lost(login, entry):
    try:
        from TwitchChannelPointsMiner.eranio import daily_summary, notify

        daily_summary.record_event("lost")
        notify.emit(
            "streak_lost",
            f"Kanal: {login}\nEndgültig verloren: die Frist ist abgelaufen.",
            dedupe=f"streak_lost:{login}",
            key=f"streak_lost|{login}|{int((entry or {}).get('expires_at') or 0)}",
        )
    except Exception:
        logger.debug("Meldung nicht gesendet", exc_info=True)


def _active_again(client, job):
    try:
        milestone = client.reward_list(job.channel_id)
    except Exception as error:
        logger.debug("Streak-Schutz %s: Kontrolle fehlgeschlagen: %s", job.login, error)
        return None
    return milestone if milestone.state == "ACTIVE" else False


def guard_job(client, job, content, deadline):
    """Tries the clips and VODs of a job. Returns "done", "failed" or
    "nothing" (no usable content) / "later" (not enough time left)."""
    clips, videos = pick_content(content, job.broadcast_ids)
    if not clips and not videos:
        return "nothing"
    result = {}

    def verify():
        milestone = _active_again(client, job)
        if milestone:
            result["value"] = milestone.value
            return True
        return False

    if clips:
        if time.time() + CLIP_SECONDS + 5 > deadline:
            return "later"
        logger.info(
            "Streak bei %s (%s) wird mit einem Clip geschützt",
            job.login,
            job.value if job.value is not None else "?",
        )
        play_clip(client, job.login, job.channel_id, clips[0])
        if _sleep(VERIFY_PAUSE_SECONDS) and verify():
            return _finish_ok(job, result)
    if videos:
        if time.time() + VOD_SECONDS + EXTRA_MINUTE_SECONDS + 20 > deadline:
            return "later" if not clips else "failed"
        logger.info(
            "Streak bei %s (%s) wird mit einem VOD geschützt (etwa 5 Minuten)",
            job.login,
            job.value if job.value is not None else "?",
        )
        if play_vod(client, job.login, job.channel_id, videos[0], verify):
            return _finish_ok(job, result)
    return "failed"


def _tell(kind, event, job, text):
    """Counts the event for the day figures and sends the push message; never
    raises and never waits (the sending has its own queue)."""
    try:
        from TwitchChannelPointsMiner.eranio import daily_summary, notify

        daily_summary.record_event(event)
        notify.emit(
            kind,
            text,
            dedupe=f"{kind}:{job.login}:{job.value}",
            key=f"{kind}|{job.key}",
        )
    except Exception:
        logger.debug("Meldung nicht gesendet", exc_info=True)


def _finish_ok(job, result):
    value = result.get("value")
    _tell(
        "streak_guardd",
        "rescued",
        job,
        f"Kanal: {job.login}, Serie: {value if value is not None else job.value} Streams.\nGeschützt.",
    )
    logger.info(
        "Serie bei %s geschützt (Wert %s)",
        job.login,
        value if value is not None else (job.value if job.value is not None else "?"),
        extra={"emoji": ":fire:"},
    )
    clear_next_stream(job.login)
    return "done"


def run_round(twitch, now=None):
    """One pass over all candidates. Never raises."""
    if not enabled():
        return
    if not STATE.round_lock.acquire(blocking=False):
        return
    try:
        _run_round(twitch, time.time() if now is None else now)
    except Exception:
        logger.debug("Streak-Schutz: Durchlauf fehlgeschlagen", exc_info=True)
    finally:
        STATE.round_lock.release()


def _run_round(twitch, now):
    gql = getattr(twitch, "gql", None)
    login_object = getattr(twitch, "twitch_login", None)
    if gql is None or login_object is None:
        return
    client = GuardClient(gql, login_object.get_user_id)
    candidates = _candidates(client, now)
    if not candidates:
        return
    jobs = collect_jobs(client, candidates, now)
    if not jobs:
        return
    contents = {}
    for start in range(0, len(jobs), RECOVERY_BATCH):
        batch = [job.login for job in jobs[start : start + RECOVERY_BATCH]]
        try:
            contents.update(client.recovery(batch))
        except Exception as error:
            logger.warning("Streak-Schutz: Clips und VODs nicht abrufbar: %s", error)
            return
    deadline = time.time() + ROUND_BUDGET_SECONDS
    for job in jobs:
        if STATE.stop.is_set():
            return
        if job.expires_at is not None and job.expires_at <= time.time():
            continue
        if job.key not in STATE.reported:
            _remember(STATE.reported, job.key, REPORTED_LIMIT)
            logger.warning(
                "Watch-Streak bei %s abgebrochen (Wert %s), prüfe Schutz bis %s",
                job.login,
                job.value if job.value is not None else "?",
                streak.format_local(job.expires_at) if job.expires_at else "?",
            )
            _tell(
                "streak_broken",
                "broken",
                job,
                f"Kanal: {job.login}, Serie: {job.value if job.value is not None else '?'} Streams.\n"
                f"Schutz möglich bis {_berlin(job.expires_at)} "
                "(Europe/Berlin). Der Miner prüft die Schutz.",
            )
        try:
            outcome = guard_job(client, job, contents.get(job.login, Content()), deadline)
        except Exception as error:
            count = STATE.errors.get(job.key, 0) + 1
            STATE.errors[job.key] = count
            logger.warning(
                "Streak-Schutz bei %s: Fehler beim Versuch %s von %s: %s",
                job.login,
                count,
                MAX_ATTEMPT_ERRORS,
                error,
            )
            logger.debug("Streak-Schutz: Fehler im Einzelnen", exc_info=True)
            if count < MAX_ATTEMPT_ERRORS:
                continue
            STATE.errors.pop(job.key, None)
            outcome = "failed"
        if outcome == "later":
            continue
        if outcome == "nothing":
            if mark_next_stream(job.login, job.channel_id, job.expires_at):
                _tell(
                    "streak_failed",
                    "failed",
                    job,
                    f"Kanal: {job.login}, Serie: {job.value} Streams.\n"
                    "Kein Clip und kein VOD gefunden. Neuer Versuch im nächsten Stream.",
                )
                logger.warning(
                    "Streak bei %s: keine Schutzinhalte (Clip oder VOD), versuche es im "
                    "nächsten Stream (Vorrang beim Zuschauen)",
                    job.login,
                )
            continue
        with STATE.lock:
            _remember(STATE.tried, job.key, TRIED_LIMIT)
            _save()
        if outcome == "failed":
            _tell(
                "streak_failed",
                "failed",
                job,
                f"Kanal: {job.login}, Serie: {job.value} Streams.\n"
                "Die Schutz ist fehlgeschlagen. Neuer Versuch im nächsten Stream.",
            )
            logger.warning(
                "Schutz bei %s fehlgeschlagen, versuche es im nächsten Stream", job.login
            )
            mark_next_stream(job.login, job.channel_id, job.expires_at)


def start(miner):
    STATE.miner = miner
    if STATE.thread is not None and STATE.thread.is_alive():
        return
    STATE.stop = threading.Event()
    stop = STATE.stop

    def loop():
        if stop.wait(FIRST_DELAY_SECONDS):
            return
        while True:
            twitch = getattr(STATE.miner, "twitch", None)
            if twitch is not None:
                run_round(twitch)
            if stop.wait(INTERVAL_SECONDS):
                return

    STATE.thread = threading.Thread(target=loop, name="Streak guard", daemon=True)
    STATE.thread.start()


# -- manual check against Twitch (no miner needed) -------------------------------------
def _describe_state(client, login, channel_id, now):
    milestone = client.reward_list(channel_id)
    lines = [f"{login} (Kanal {channel_id}): Stand {milestone.state}, Wert {milestone.value}"]
    missed = _open_missed(milestone, now)
    for item in missed:
        lines.append(
            "  verpasster Stream: Sendung "
            + (",".join(item.broadcast_ids) or "unbekannt")
            + f", Frist bis {streak.format_local(item.expires_at) if item.expires_at else '?'}"
        )
    return milestone, missed, lines


def check_status(client, login, channel_id, now=None):
    """Lines describing the RewardList state and the protection content found."""
    now = time.time() if now is None else now
    milestone, missed, lines = _describe_state(client, login, channel_id, now)
    if milestone.state != "SUSPENDED" or not missed:
        lines.append("  keine offene Schutz")
        return lines
    job = make_job(login, channel_id, milestone, missed)
    content = client.recovery([login]).get(login, Content())
    clips, videos = pick_content(content, job.broadcast_ids)
    lines.append(f"  Clips fuer den verpassten Stream: {len(clips)}")
    lines.append(f"  VODs (ab {MIN_VOD_SECONDS} s) fuer den verpassten Stream: {len(videos)}")
    if not clips and not videos:
        lines.append("  kein Schutzinhalt, nur im naechsten Stream moeglich")
    return lines


def manual_guard(client, login, channel_id, now=None):
    """Runs the protection for one channel and returns the result lines."""
    now = time.time() if now is None else now
    milestone, missed, lines = _describe_state(client, login, channel_id, now)
    if milestone.state != "SUSPENDED" or not missed:
        lines.append("  keine offene Schutz")
        return lines
    job = make_job(login, channel_id, milestone, missed)
    content = client.recovery([login]).get(login, Content())
    outcome = guard_job(client, job, content, time.time() + ROUND_BUDGET_SECONDS)
    if outcome == "done":
        lines.append("  Ergebnis: geschützt")
    elif outcome == "nothing":
        lines.append("  Ergebnis: kein Schutzinhalt, nur im naechsten Stream moeglich")
    else:
        lines.append("  Ergebnis: fehlgeschlagen, Schutz im naechsten Stream")
    return lines


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m TwitchChannelPointsMiner.eranio.streak_guard",
        description="Prueft die Streak-Schutz einmal von Hand gegen Twitch.",
    )
    parser.add_argument("--user", required=True, help="Konto des Miners")
    parser.add_argument(
        "--folder",
        default=".",
        help="Ordner des Miners (enthaelt cookies/<konto>.pkl), Standard: aktueller Ordner",
    )
    parser.add_argument("--android", action="store_true", help="Android-Login (cookies/<konto>-android.pkl)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", metavar="LOGIN", help="Stand und Schutzinhalte anzeigen")
    group.add_argument("--guard", metavar="LOGIN", help="Schutz ausfuehren und Stand pruefen")
    args = parser.parse_args(argv)

    from TwitchChannelPointsMiner.classes.Twitch import Twitch
    from TwitchChannelPointsMiner.utils import get_user_agent

    os.chdir(args.folder)
    twitch = Twitch(args.user, get_user_agent("CHROME"), android_login=args.android)
    if not os.path.isfile(twitch.cookies_file):
        print(f"Keine Anmeldedatei gefunden: {twitch.cookies_file}")
        return 2
    twitch.twitch_login.load_cookies(twitch.cookies_file)
    twitch.twitch_login.set_token(twitch.twitch_login.get_auth_token())
    login = (args.status or args.guard).lower()
    channel_id = twitch.get_channel_id(login)
    client = GuardClient(twitch.gql, twitch.twitch_login.get_user_id)
    STATE.path = None
    if args.status:
        lines = check_status(client, login, channel_id)
    else:
        lines = manual_guard(client, login, channel_id)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

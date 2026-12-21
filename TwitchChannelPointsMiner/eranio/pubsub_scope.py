"""PubSub topics only for channels that need them.

Cause of the growing socket count: the base subscribes every channel it ever
tracks to up to five topics (video-playback, raid, predictions, moments,
community goals), including the hundreds of live channels that drop discovery
adds on each category refresh. Twitch accepts 50 topics per socket, so 481
followed channels (3 topics each) need 30 sockets and 400 discovered ones
added 24 more, each with a thread pair.

Rule:
- followed, configured and badge-free channels keep their topics (points,
  streaks, raids, claims),
- a channel found only by drop discovery (category, wildcard, badge) gets
  topics only while the miner watches it (``is_watching``); its online state
  is polled anyway (Twitch.send_minute_watched_events refreshes stale
  discovered streamers every 2 minutes),
- ``sync`` runs once a minute: it subscribes what is missing, unsubscribes
  discovered channels that are no longer watched and lets the pool close
  sockets that became unnecessary (WebSocketsPool.remove_streamer_topics).

``WebSocketsPool.submit`` calls ``wants_topics`` so the base's subscribe code
on adding a channel stays unchanged.
"""

import logging
import threading

from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    DROP_DISCOVERY_SOURCES,
    discovery_sources,
)

logger = logging.getLogger(__name__)

SYNC_SECONDS = 60
_started = False
_lock = threading.Lock()


def wants_topics(streamer):
    """False for a channel that only drop discovery found and nobody watches."""
    sources = discovery_sources(streamer)
    if sources - DROP_DISCOVERY_SOURCES:
        return True
    return getattr(streamer, "is_watching", False) is True


def topics_for(streamer):
    """The channel topics the base subscribes for ``streamer``."""
    settings = getattr(streamer, "settings", None)
    topics = [PubsubTopic("video-playback-by-id", streamer=streamer)]
    if getattr(settings, "follow_raid", False) is True:
        topics.append(PubsubTopic("raid", streamer=streamer))
    if getattr(settings, "make_predictions", False) is True:
        topics.append(PubsubTopic("predictions-channel-v1", streamer=streamer))
    if getattr(settings, "claim_moments", False) is True:
        topics.append(PubsubTopic("community-moments-channel-v1", streamer=streamer))
    if getattr(settings, "community_goals", False) is True:
        topics.append(PubsubTopic("community-points-channel-v1", streamer=streamer))
    return topics


def sync(pool, streamers):
    """Bring the pool's channel topics in line with ``wants_topics``.
    Returns (channels subscribed, channels unsubscribed)."""
    if pool is None:
        return 0, 0
    snapshot = list(streamers)
    have = pool.streamers_with_topics()
    tracked = {id(s) for s in snapshot}
    # Channels no longer in the list (retired elsewhere) must not keep sockets.
    drop = [s for key, s in have.items() if key not in tracked]
    drop += [s for s in snapshot if id(s) in have and not wants_topics(s)]
    add = [s for s in snapshot if id(s) not in have and wants_topics(s)]
    if drop:
        pool.remove_streamer_topics(*drop)
    for streamer in add:
        # channel_id can be missing on a half-built streamer.
        if getattr(streamer, "channel_id", None) is None:
            continue
        for topic in topics_for(streamer):
            pool.submit(topic)
    return len(add), len(drop)


def _loop(miner):
    stop = threading.Event()
    while not stop.wait(SYNC_SECONDS):
        pool = getattr(miner, "ws_pool", None)
        if pool is not None and getattr(pool, "ended", False) is True:
            return
        try:
            added, dropped = sync(pool, miner.streamers)
            if added or dropped:
                logger.info(
                    "PubSub: %d channels subscribed, %d released, %d sockets",
                    added,
                    dropped,
                    len(pool.ws) if pool is not None else 0,
                )
        except Exception:
            logger.debug("PubSub sync failed", exc_info=True)


def start(miner):
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, args=(miner,), name="pubsub-sync", daemon=True).start()

"""Raids are joined from every followed channel with follow_raid.

The points for joining a raid are credited to the raiding channel, so they
should be collected for every followed channel, not only for the channels the
minute watcher currently watches. Joining only sends one request; the target
channel is not watched afterwards.

``may_join`` is the single decision point called from ``Twitch.update_raid``.
Set ``JOIN_UNWATCHED`` to ``False`` to join only raids of watched channels.
"""

JOIN_UNWATCHED = True


def may_join(streamer):
    """True when the raid announced by ``streamer`` should be joined."""
    if JOIN_UNWATCHED:
        return True
    return getattr(streamer, "is_watching", False) is True

"""Order of the free badges that stand before the other drops.

Short first: of the badges that can be reached on a live channel and can still
be finished, the one with the fewest missing minutes comes first (a difference
of up to ``NEAR_MINUTES`` is decided by the earlier end). A short badge
(``SHORT_MINUTES`` missing at most), or one that needs at least ``LEAD_MINUTES``
less than a long running one, interrupts it and the long one goes on
afterwards (it does not take the place back while the shorter one is live); a running one that needs at most ``SHORT_MINUTES`` or
only ``DONE_MINUTES`` more is not interrupted (unless the new one would
expire). Twitch does not count every watched minute, so the minutes that are
credited are measured per campaign and the missing minutes are divided by that
share before they are compared with the time left.
"""

import threading

NEAR_MINUTES = 15
SHORT_MINUTES = 120
DONE_MINUTES = 15
LEAD_MINUTES = 120
TIGHT_MINUTES = 90
DEFAULT_SHARE = 0.85
MIN_SHARE = 0.5
MAX_SHARE = 1.0
MEASURE_MINUTES = 30
MAX_GAP_SECONDS = 10 * 60

NOTE_TIGHT = "zeitlich knapp"
NOTE_LOST = (
    "voraussichtlich nicht mehr zu schaffen, Twitch rechnet nicht jede Minute an"
)


class Flag:
    def __init__(self, live, remaining, end, minutes_left, share):
        self.live = live
        self.remaining = remaining
        self.end = end
        self.share = share
        self.effective = remaining / share
        self.buffer = (
            minutes_left - self.effective if minutes_left is not None else None
        )
        self.tight = self.buffer is not None and self.buffer < 0

    @property
    def note(self):
        if self.tight:
            return NOTE_LOST
        if self.buffer is not None and self.buffer < TIGHT_MINUTES:
            return NOTE_TIGHT
        return None


class Credit:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.tracks = {}
        self.pick = None

    def share(self, cid):
        track = self.tracks.get(cid)
        if track is None or track["watched"] < MEASURE_MINUTES:
            return DEFAULT_SHARE
        return min(MAX_SHARE, max(MIN_SHARE, track["credited"] / track["watched"]))

    def measure(self, cid, credited, now):
        """Book what one stretch of watching this campaign brought.

        Called with the campaign that is being watched (None when nothing
        is) and the minutes Twitch has credited so far.
        """
        with self.lock:
            if cid is None or credited is None:
                self.pick = None
                return
            track = self.tracks.setdefault(
                cid, {"watched": 0.0, "credited": 0.0, "at": None, "last": None}
            )
            if self.pick == cid and track["at"] is not None:
                gap = now - track["at"]
                gained = credited - track["last"]
                if 0 < gap <= MAX_GAP_SECONDS and gained >= 0:
                    track["watched"] += gap / 60
                    track["credited"] += gained
            track["at"] = now
            track["last"] = credited
            self.pick = cid


CREDIT = Credit()


def make_flag(live, remaining, end_at, now_dt, share):
    left = (end_at - now_dt).total_seconds() / 60 if end_at else None
    return Flag(
        live, remaining, end_at.timestamp() if end_at else float("inf"), left, share
    )


def _sorted(ids, info_flag):
    first = sorted(ids, key=lambda cid: info_flag(cid).remaining)
    result = []
    cluster = []
    for cid in first:
        if (
            cluster
            and info_flag(cid).remaining - info_flag(cluster[0]).remaining
            > NEAR_MINUTES
        ):
            result.extend(sorted(cluster, key=lambda c: info_flag(c).end))
            cluster = []
        cluster.append(cid)
    result.extend(sorted(cluster, key=lambda c: info_flag(c).end))
    return result


def order(ids, flag_of, sticky):
    """The ids in working order (see the module text)."""
    ids = list(ids)
    live = [c for c in ids if flag_of(c).live and not flag_of(c).tight]
    unsure = [c for c in ids if flag_of(c).live and flag_of(c).tight]
    away = [c for c in ids if not flag_of(c).live]
    result = _sorted(live, flag_of) + _sorted(unsure, flag_of) + _sorted(away, flag_of)
    if sticky in result and result[0] != sticky:
        running = flag_of(sticky)
        best = flag_of(result[0])
        if running.live and not (running.tight and not best.tight):
            if not interrupts(best, running):
                result.remove(sticky)
                result.insert(0, sticky)
    return result


def interrupts(new, running):
    """Whether ``new`` takes the place of the running campaign."""
    if new.tight or running.remaining <= DONE_MINUTES:
        return False
    if running.remaining > SHORT_MINUTES and (
        new.remaining <= SHORT_MINUTES
        or running.remaining - new.remaining >= LEAD_MINUTES
    ):
        return True
    if new.remaining > SHORT_MINUTES:
        return False
    would_expire = new.buffer is not None and new.buffer < running.effective
    spared = running.buffer is None or running.buffer >= new.effective
    return would_expire and spared

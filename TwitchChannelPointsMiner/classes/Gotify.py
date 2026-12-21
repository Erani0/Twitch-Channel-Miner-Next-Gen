from textwrap import dedent
from urllib.parse import parse_qs, urlsplit

import requests

from TwitchChannelPointsMiner.classes.NotificationError import (
    SendResult,
    format_request_failure,
)
from TwitchChannelPointsMiner.classes.Settings import Events

TIMEOUT = (5, 15)


def split_endpoint(endpoint):
    """``https://host/message?token=ABC`` -> ``("https://host", "ABC")``.
    Missing parts come back as ``None``."""

    try:
        parts = urlsplit(str(endpoint or "").strip())
    except ValueError:
        return None, None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None, None
    path = parts.path
    if path.rstrip("/").endswith("/message"):
        path = path.rstrip("/")[: -len("/message")]
    base = f"{parts.scheme}://{parts.netloc}{path}".rstrip("/")
    tokens = parse_qs(parts.query).get("token") or []
    return base, (tokens[0] if tokens and tokens[0] else None)


def join_endpoint(base, token):
    """The reverse of ``split_endpoint``."""

    return f"{str(base).rstrip('/')}/message?token={token}"


class Gotify(object):
    __slots__ = ["endpoint", "priority", "events"]

    def __init__(self, endpoint: str, priority: int, events: list):
        self.endpoint = endpoint
        self.priority = priority
        self.events = [str(e) for e in events]

    @staticmethod
    def post_message(address, token, payload):
        """The one place that talks to a Gotify server (token only in the header,
        the miner's own messages and the log events both use it)."""

        return requests.post(
            url=str(address).rstrip("/") + "/message",
            json=payload,
            headers={"X-Gotify-Key": token},
            timeout=TIMEOUT,
        )

    def send(
        self,
        message: str,
        event: Events,
        title=None,
        priority=None,
        extras=None,
    ) -> SendResult:
        """``title``, ``priority`` and ``extras`` (markdown, big image) are
        optional; without them the call behaves as before."""

        if str(event) in self.events:
            try:
                if title is None and priority is None and extras is None:
                    response = requests.post(
                        url=self.endpoint,
                        data={
                            "message": dedent(message),
                            "priority": self.priority,
                        },
                        timeout=TIMEOUT,
                    )
                else:
                    base, token = split_endpoint(self.endpoint)
                    payload = {
                        "message": dedent(message),
                        "priority": self.priority if priority is None else priority,
                    }
                    if title:
                        payload["title"] = title
                    if extras:
                        payload["extras"] = extras
                    response = self.post_message(base, token, payload)
                response.raise_for_status()
                return SendResult(True, None)
            except requests.RequestException as error:
                return SendResult(False, format_request_failure("Gotify", error))
        return SendResult(False, "This event is not enabled for Gotify.")

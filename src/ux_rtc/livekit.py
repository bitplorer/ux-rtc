"""Calls over a LiveKit server: tokens to enter, and putting people out."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import random
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

_log = logging.getLogger("ux_rtc")

TOKEN_S = 10  # to enter with; LiveKit allows a minute more for clocks that differ
EVERY_S = 30  # at most, between two looks
PAUSE_S = 1  # at least
_TIMEOUT_S = 5
_SKEW_S = 5  # as ux-channel: the clock of the worker that signed a ticket may be ahead


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class LiveKit:
    """One LiveKit server, and the rooms on it whose names start with ``prefix``."""

    def __init__(self, url: str, key: str, secret: str, *, prefix: str) -> None:
        self.url, self._key, self._secret, self._prefix = url, key, secret, prefix
        self._lock, self._wake = threading.Lock(), threading.Event()
        # Person and ticket -> up to which time of a ticket. LiveKit gives who is in a new token at each visit,
        # and a server of your own takes it after a removal. So nobody knows when the last one ends.
        # shortcut: kept as long as the process runs, a few hundred bytes for each sign-out; a webhook could end that
        self._out: dict[tuple[str, str | None], float] = {}
        self._thread: threading.Thread | None = None

    def _token(self, grant: dict[str, Any], **claims: Any) -> str:
        now = int(time.time())
        claims = {"iss": self._key, "nbf": now, "exp": now + TOKEN_S, "video": grant, **claims}
        text = ".".join(_b64(json.dumps(part).encode()) for part in ({"alg": "HS256", "typ": "JWT"}, claims))
        return f"{text}.{_b64(hmac.new(self._secret.encode(), text.encode(), hashlib.sha256).digest())}"

    def join_token(self, room: str, person: str, *, name: str, publish: bool, at: str) -> str:
        """Every right is written out: LiveKit allows sending and receiving when a token does not name them."""
        grant = {
            "roomJoin": True,
            "room": self._prefix + room,
            "canSubscribe": True,
            "canPublish": publish,
            "canPublishData": publish,
            "canUpdateOwnMetadata": False,  # it says with which ticket the person came
        }
        return self._token(grant, sub=person, name=name, metadata=at)

    def put_out(self, person: str, *, at: str | None = None) -> None:
        """Remove ``person`` from every room, and again if they come back with an old token.

        With ``at`` only who came with that ticket, else with any ticket signed so far. Does not wait.
        """
        with self._lock:
            self._out[person, at] = time.time() + _SKEW_S
            self._wake.set()
            if self._thread is None:
                self._thread = threading.Thread(target=self._watch, name="ux-rtc-livekit", daemon=True)
                self._thread.start()

    def _watch(self) -> None:
        while True:
            self._wake.clear()
            try:
                self._sweep()
            except Exception as error:  # its text can hold what the server answered
                _log.error("LiveKit cannot be reached to put people out: %s", type(error).__name__)
            time.sleep(PAUSE_S)
            self._wake.wait(random.uniform(EVERY_S / 2, EVERY_S))  # nobody can stay by leaving before each look

    def _sweep(self) -> None:
        # shortcut: asks for each room once, so with thousands of rooms a sweep takes long; then one worker should do it
        with self._lock:
            out = dict(self._out)
        failed = None
        with _Server(self.url, self._token) as ask:
            for room in ask("ListRooms", {"roomList": True}).get("rooms") or ():
                try:
                    if str(room.get("name")).startswith(self._prefix):
                        self._clear(ask, room["name"], out)
                except Exception as error:  # the other rooms first
                    failed = error
        if failed:
            raise failed

    def _clear(self, ask: _Server, room: str, out: dict[tuple[str, str | None], float]) -> None:
        admin = {"roomAdmin": True, "room": room}
        for one in ask("ListParticipants", admin, room=room).get("participants") or ():
            person, at = one.get("identity"), one.get("metadata")
            marks = [key for key in ((person, None), (person, at)) if key in out]
            if any(key[1] is not None or _signed(at) <= out[key] for key in marks):
                ask("RemoveParticipant", admin, room=room, identity=person, revoke_token_ts=int(time.time()))


def _signed(at: Any) -> float:
    try:
        return float(at)
    except (TypeError, ValueError):
        return 0.0


class _Server:
    """LiveKit's API over one connection. No redirects: the token must not go elsewhere."""

    def __init__(self, url: str, token: Callable[[dict[str, Any]], str]) -> None:
        parts = urlsplit(url)
        kind = http.client.HTTPSConnection if parts.scheme == "wss" else http.client.HTTPConnection
        self._conn = kind(parts.hostname or "", parts.port, timeout=_TIMEOUT_S)
        self._path, self._token = parts.path.rstrip("/"), token

    def __enter__(self) -> _Server:
        return self

    def __exit__(self, *_: object) -> None:
        self._conn.close()

    def __call__(self, method: str, grant: dict[str, Any], **body: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._token(grant)}", "Content-Type": "application/json"}
        try:
            self._conn.request("POST", f"{self._path}/twirp/livekit.RoomService/{method}", json.dumps(body), headers)
            answer = self._conn.getresponse()
            text = answer.read()
        except Exception:
            self._conn.close()  # after a timeout it takes no other request; the next one opens it again
            raise
        if answer.status == 404:  # the room or the person is gone
            return {}
        if answer.status != 200:
            raise ConnectionError(f"LiveKit answered {answer.status}")
        return json.loads(text)

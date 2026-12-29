"""Calls over a LiveKit server: tokens to enter, and putting people out."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

_log = logging.getLogger("ux_rtc")

TOKEN_S = 10  # to enter with; LiveKit allows a minute more for clocks that differ
# LiveKit renews the token of who is in, for ten minutes each time. A server of your own still takes
# it after a removal, so somebody could come back that long.
WATCH_S = 600 + 60 + TOKEN_S + 30
EVERY_S = 30
_TIMEOUT_S = 5
_SKEW_S = 5  # as ux-channel: the clock of the worker that signed a ticket may be ahead


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class LiveKit:
    """One LiveKit server, and the rooms on it whose names start with ``prefix``."""

    def __init__(self, url: str, key: str, secret: str, *, prefix: str) -> None:
        self.url, self._key, self._secret, self._prefix = url, key, secret, prefix
        self._lock, self._wake = threading.Lock(), threading.Event()
        self._out: dict[tuple[str, str | None], tuple[float, float]] = {}  # until which ticket, until when to look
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
        now = time.time()
        with self._lock:
            self._out[person, at] = now + _SKEW_S, now + WATCH_S
            self._wake.set()
            if self._thread is None:
                self._thread = threading.Thread(target=self._watch, name="ux-rtc-livekit", daemon=True)
                self._thread.start()

    def _watch(self) -> None:
        while True:
            self._wake.clear()
            started = time.time()
            try:
                self._sweep()
            except Exception as error:  # its text can hold what the server answered
                _log.error("LiveKit cannot be reached to put people out: %s", type(error).__name__)
            else:
                with self._lock:
                    self._out = {key: mark for key, mark in self._out.items() if mark[1] > started}
                    if not self._out:
                        self._thread = None
                        return
            self._wake.wait(EVERY_S)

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

    def _clear(self, ask: _Server, room: str, out: dict[tuple[str, str | None], tuple[float, float]]) -> None:
        admin = {"roomAdmin": True, "room": room}
        for one in ask("ListParticipants", admin, room=room).get("participants") or ():
            person, at = one.get("identity"), one.get("metadata")
            marks = [key for key in ((person, None), (person, at)) if key in out]
            if any(key[1] is not None or _signed(at) <= out[key][0] for key in marks):
                ask("RemoveParticipant", admin, room=room, identity=person, revoke_token_ts=int(time.time()))
                self._keep(marks)

    def _keep(self, marks: list[tuple[str, str | None]]) -> None:
        """Who was in had a fresh token until now."""
        with self._lock:
            for key in marks:
                self._out[key] = self._out[key][0], time.time() + WATCH_S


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
        self._conn.request("POST", f"{self._path}/twirp/livekit.RoomService/{method}", json.dumps(body), headers)
        answer = self._conn.getresponse()
        text = answer.read()
        if answer.status == 404:  # the room or the person is gone
            return {}
        if answer.status != 200:
            raise ConnectionError(f"LiveKit answered {answer.status}")
        return json.loads(text)

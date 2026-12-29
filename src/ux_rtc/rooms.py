"""Who is in which room, and the messages that wait for each of them."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

MAX_SIGNAL_BYTES = 32_768
INBOX_MAX = 50  # of each sender: a browser that does not read them has lost the call anyway
MAX_TABS = 3  # of one person in a room, or one could take all places


class RoomFull(Exception):
    pass


class NotInRoom(Exception):
    pass


class Replaced(Exception):
    pass


def clean_signal(kind: Any, payload: Any) -> dict[str, Any] | None:
    """What the browser of the other side gets: the fields it knows and nothing else."""
    if kind in ("offer", "answer"):
        sdp = payload.get("sdp") if isinstance(payload, dict) else None
        if not isinstance(sdp, str) or not sdp.startswith("v="):
            raise ValueError(f"an {kind} needs its sdp")
        clean: dict[str, Any] | None = {"type": kind, "sdp": sdp}
    elif kind == "ice":
        if payload is None:  # the last one
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("candidate"), str):
            raise ValueError("ice needs a candidate, or null after the last one")
        clean = {"candidate": payload["candidate"]}
        for name, kinds in (("sdpMid", str), ("sdpMLineIndex", int), ("usernameFragment", str)):
            if payload.get(name) is not None:
                if not isinstance(payload[name], kinds):
                    raise ValueError(f"{name} of a candidate is not valid")
                clean[name] = payload[name]
    else:
        raise ValueError("kind is offer, answer or ice")
    if len(json.dumps(clean)) > MAX_SIGNAL_BYTES:
        raise ValueError(f"{kind} is larger than {MAX_SIGNAL_BYTES} bytes")
    return clean


class Rooms(Protocol):
    """Every call may come from any thread.

    A peer is ``{"id", "name", "entered"}``. ``entered`` changes when it was away and came back:
    the others then have to connect to it anew.
    """

    def enter(
        self, room: str, peer: str, *, person: str, name: str, conn: str, since: int, take: bool = True
    ) -> tuple[list[dict], list[dict]]:
        """Come in, or stay. Returns the peers, and the signals after ``since``; the older ones are forgotten.

        A connection takes its peer once. After that, with ``take=False``, it is ``Replaced`` if another
        one has it or if it is out: an old socket must neither hold a peer nor bring it back.
        """

    def signal(self, room: str, sender: str, to: str, kind: str, payload: Any) -> None: ...

    def leave(self, room: str, peer: str, *, conn: str) -> None:
        """Only for the connection that has the peer: an old socket must not end the new one."""

    def listen(self, room: str, peer: str, wake: Callable[[], None]) -> Callable[[], None]:
        """``wake`` runs when ``enter`` would return something new. Returns what stops that."""

    def close(self) -> None: ...


def superfluous(inbox: list[dict[str, Any]], sender: str, peers: Iterable[str]) -> list[dict[str, Any]]:
    """What goes before one more signal of ``sender``: of those who left, and the oldest of the sender's own."""
    mine = [signal for signal in inbox if signal["from"] == sender]
    return [signal for signal in inbox if signal["from"] not in peers] + mine[: max(0, len(mine) + 1 - INBOX_MAX)]


class Listeners:
    """The open sockets of this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wakes: dict[tuple[str, str], list[Callable[[], None]]] = {}

    def listen(self, room: str, peer: str, wake: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._wakes.setdefault((room, peer), []).append(wake)

        def stop() -> None:
            with self._lock:
                if wake in (wakes := self._wakes.get((room, peer), [])):
                    wakes.remove(wake)
                if not wakes:
                    self._wakes.pop((room, peer), None)

        return stop

    def wake(self, room: str, peers: list[str]) -> None:
        with self._lock:
            wakes = [wake for peer in peers for wake in self._wakes.get((room, peer), ())]
        for wake in wakes:
            wake()


def check_place(peers: Iterable[str], person: str, max_peers: int) -> None:
    """``RoomFull`` if ``person`` cannot come in. ``peers`` says of each peer whose it is.

    Refused and not swapped for an older tab: two open tabs would throw each other out without end.
    """
    peers = list(peers)
    if len(peers) >= max_peers:
        raise RoomFull(f"the room is full: {max_peers} are in it")
    if peers.count(person) >= MAX_TABS:
        raise RoomFull(f"you are in this room {MAX_TABS} times already")


def next_id(last: int) -> int:
    """Not below the clock: a page stays open over a restart, and asks for what is after the last it has seen."""
    return max(last + 1, int(time.time() * 1000))


@dataclass
class _Peer:
    person: str
    name: str
    entered: int
    seen: float = 0.0
    conn: str = ""
    inbox: list[dict[str, Any]] = field(default_factory=list)


class MemoryRooms(Listeners):
    """For one process."""

    def __init__(self, *, max_peers: int, peer_ttl_s: float) -> None:
        super().__init__()
        self._max_peers, self._ttl = max_peers, peer_ttl_s
        self._rooms: dict[str, dict[str, _Peer]] = {}
        self._rooms_lock = threading.Lock()
        self._last = 0
        self._sweep_at = 0.0

    def enter(
        self, room: str, peer: str, *, person: str, name: str, conn: str, since: int, take: bool = True
    ) -> tuple[list[dict], list[dict]]:
        now = time.monotonic()
        changed: list[tuple[str, list[str]]] = []
        try:
            with self._rooms_lock:
                if now >= self._sweep_at:
                    changed += self._sweep(now)
                peers = self._rooms.get(room, {})
                if self._drop_silent(peers, now):
                    changed.append((room, list(peers)))
                me = peers.get(peer)
                if not take and (me is None or me.conn != conn):
                    raise Replaced("another connection has this peer")
                if me is None:
                    check_place((one.person for one in peers.values()), person, self._max_peers)
                    self._last = next_id(self._last)
                    me = _Peer(person, name, self._last, conn=conn)
                    changed.append((room, list(peers)))
                    peers[peer] = me
                    self._rooms[room] = peers
                elif me.conn != conn:
                    changed.append((room, [peer]))  # the old connection has to see it
                me.seen, me.conn, me.person = now, conn, person  # a new ticket can be a new person
                me.inbox = [signal for signal in me.inbox if signal["id"] > since]
                found = [{"id": key, "name": one.name, "entered": one.entered} for key, one in sorted(peers.items())]
                return found, list(me.inbox)
        finally:
            for where, whom in changed:
                self.wake(where, whom)

    def signal(self, room: str, sender: str, to: str, kind: str, payload: Any) -> None:
        payload = clean_signal(kind, payload)
        with self._rooms_lock:
            peers = self._rooms.get(room, {})
            if sender not in peers or to not in peers:
                raise NotInRoom("not in the room")
            self._last = next_id(self._last)
            inbox = peers[to].inbox
            for old in superfluous(inbox, sender, peers):
                inbox.remove(old)
            inbox.append({"id": self._last, "from": sender, "kind": kind, "payload": payload})
        self.wake(room, [to])

    def leave(self, room: str, peer: str, *, conn: str) -> None:
        with self._rooms_lock:
            peers = self._rooms.get(room, {})
            if peer not in peers or peers[peer].conn != conn:
                return
            del peers[peer]
            left = list(peers)
            if not peers:
                del self._rooms[room]
        self.wake(room, left)

    def close(self) -> None:
        pass

    def _drop_silent(self, peers: dict[str, _Peer], now: float) -> bool:
        silent = [key for key, peer in peers.items() if now - peer.seen > self._ttl]
        for key in silent:
            del peers[key]
        return bool(silent)

    def _sweep(self, now: float) -> list[tuple[str, list[str]]]:
        """Rooms that nobody asks for any more."""
        self._sweep_at = now + self._ttl
        changed = [(room, list(peers)) for room, peers in self._rooms.items() if self._drop_silent(peers, now)]
        self._rooms = {room: peers for room, peers in self._rooms.items() if peers}
        return changed

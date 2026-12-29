"""Rooms that all workers share."""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from ux_rtc.rooms import Listeners, NotInRoom, Replaced, check_place, clean_signal, next_id, superfluous

_log = logging.getLogger("ux_rtc")


class RedisRooms(Listeners):
    """A hash of peers for each room, and a list of signals for each peer.

    A peer id has a fixed length, so ``room:peer`` names one inbox, whatever the room is called.
    The channel ``wake`` only says that there is something new: a lost message delays, it loses nothing.
    """

    def __init__(self, url: str, *, prefix: str, max_peers: int, peer_ttl_s: float) -> None:
        super().__init__()
        import redis  # only with a Redis

        # As ux-channel does it: a Redis that hangs must not hang the worker.
        self._redis = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
        self._prefix, self._max_peers, self._ttl = prefix, max_peers, peer_ttl_s
        self._name = secrets.token_hex(8)
        self._reader: threading.Thread | None = None
        self._closed = threading.Event()

    def _room(self, room: str) -> str:
        return f"{self._prefix}:peers:{room}"

    def _inbox(self, room: str, peer: str) -> str:
        return f"{self._prefix}:inbox:{room}:{peer}"

    def _present(self, pipe: Any, room: str, now: float) -> tuple[dict[str, dict], list[str]]:
        peers = {key: json.loads(text) for key, text in pipe.hgetall(self._room(room)).items()}
        silent = [key for key, peer in peers.items() if now - peer["seen"] > self._ttl]
        return {key: peer for key, peer in peers.items() if key not in silent}, silent

    def enter(
        self, room: str, peer: str, *, person: str, name: str, conn: str, since: int, take: bool = True
    ) -> tuple[list[dict], list[dict]]:
        key, inbox = self._room(room), self._inbox(room, peer)

        def write(pipe: Any) -> tuple[dict[str, dict], list[dict], list[str]]:
            now = time.time()
            peers, silent = self._present(pipe, room, now)
            new = peer not in peers
            if not take and (new or peers[peer]["conn"] != conn):
                raise Replaced("another connection has this peer")
            if new:
                check_place((one["person"] for one in peers.values()), person, self._max_peers)
            tell = [other for other in peers if other != peer] if new or silent else []
            if not new and peers[peer]["conn"] != conn:
                tell.append(peer)  # the old connection has to see it
            waiting = [] if new else [json.loads(text) for text in pipe.lrange(inbox, 0, -1)]
            signals = [signal for signal in waiting if signal["id"] > since]
            me = {"name": name, "entered": next_id(0)} if new else peers[peer]
            peers[peer] = {**me, "seen": now, "conn": conn, "person": person}
            pipe.multi()
            for gone in silent:
                pipe.hdel(key, gone)
                pipe.delete(self._inbox(room, gone))
            if new:
                pipe.delete(inbox)
            elif len(signals) < len(waiting):
                pipe.ltrim(inbox, len(waiting) - len(signals), -1)
            pipe.hset(key, peer, json.dumps(peers[peer]))
            pipe.expire(key, int(self._ttl * 3))
            pipe.expire(inbox, int(self._ttl * 3))
            return peers, signals, tell

        peers, signals, tell = self._redis.transaction(write, key, inbox, value_from_callable=True)
        if tell:
            self._tell(room, tell)
        return [{"id": k, "name": p["name"], "entered": p["entered"]} for k, p in sorted(peers.items())], signals

    def signal(self, room: str, sender: str, to: str, kind: str, payload: Any) -> None:
        payload = clean_signal(kind, payload)
        inbox, last = self._inbox(room, to), f"{self._prefix}:last:{room}"

        def write(pipe: Any) -> None:
            peers, _ = self._present(pipe, room, time.time())
            if sender not in peers or to not in peers:
                raise NotInRoom("not in the room")
            # Written together with the signal, so the ids rise within an inbox.
            number = next_id(int(pipe.get(last) or 0))
            waiting = {(one := json.loads(text))["id"]: (one, text) for text in pipe.lrange(inbox, 0, -1)}
            old = superfluous([one for one, _ in waiting.values()], sender, peers)
            pipe.multi()
            for one in old:
                pipe.lrem(inbox, 1, waiting[one["id"]][1])
            pipe.set(last, number, ex=int(self._ttl * 3))
            pipe.rpush(inbox, json.dumps({"id": number, "from": sender, "kind": kind, "payload": payload}))
            pipe.expire(inbox, int(self._ttl * 3))

        self._redis.transaction(write, last, inbox)
        self._tell(room, [to])

    def leave(self, room: str, peer: str, *, conn: str) -> None:
        key = self._room(room)

        def write(pipe: Any) -> list[str] | None:
            peers, _ = self._present(pipe, room, time.time())
            pipe.multi()
            if peer not in peers or peers[peer]["conn"] != conn:
                return None
            pipe.hdel(key, peer)
            pipe.delete(self._inbox(room, peer))
            return [other for other in peers if other != peer]

        if left := self._redis.transaction(write, key, value_from_callable=True):
            self._tell(room, left)

    def _me(self) -> str:
        """This worker. With the process, since a fork copies the name."""
        return f"{self._name}:{os.getpid()}"

    def _tell(self, room: str, peers: list[str]) -> None:
        self.wake(room, peers)  # this process at once
        try:
            self._redis.publish(f"{self._prefix}:wake", json.dumps([self._me(), room, peers]))
        except Exception as error:  # what it announces is stored: the next look finds it
            _log.warning("Redis did not pass a wake on: %s", type(error).__name__)

    def listen(self, room: str, peer: str, wake: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            # Here and not at the start: a thread does not survive the fork of a server.
            if self._reader is None or not self._reader.is_alive():
                self._closed = threading.Event()
                self._reader = threading.Thread(target=self._read, args=(self._closed,), name="ux-rtc", daemon=True)
                self._reader.start()
        return super().listen(room, peer, wake)

    def _read(self, closed: threading.Event) -> None:
        down = False
        while not closed.is_set():
            try:
                with self._redis.pubsub(ignore_subscribe_messages=True) as pub:
                    pub.subscribe(f"{self._prefix}:wake")
                    while not closed.is_set():
                        message = pub.get_message(timeout=1.0)
                        if down:
                            down = False
                            _log.warning("Redis is back")
                        if message:
                            sender, room, peers = json.loads(message["data"])
                            if sender != self._me():
                                self.wake(room, peers)
            except Exception as error:
                if closed.is_set():
                    return
                if not down:
                    down = True
                    _log.warning("Redis is down, calls wait for it: %s", type(error).__name__)
                closed.wait(1.0)

    def close(self) -> None:
        """The next ``listen`` starts again."""
        self._closed.set()
        if self._reader is not None:
            self._reader.join(timeout=3)
            self._reader = None
        self._redis.close()

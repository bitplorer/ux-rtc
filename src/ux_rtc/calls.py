"""The routes ``/calls``, ``/calls/ws`` and ``/calls/livekit``. A ticket opens them, and says all about its holder."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import logging
import re
import secrets
import time
from typing import Any, NamedTuple

from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, Response
from ux_channel.asgi import add_route, add_socket, off_loop
from ux_channel.security import rate_limiter

from ux_rtc.config import RtcConfig
from ux_rtc.livekit import LiveKit
from ux_rtc.redis_rooms import RedisRooms
from ux_rtc.rooms import MemoryRooms, NotInRoom, Replaced, RoomFull

_log = logging.getLogger("ux_rtc")
_TAB = re.compile(r"[A-Za-z0-9_-]{32,64}")
_HELLO_S = 10
_OFF = {"limit": "each person has a budget of their own, and no ticket costs one signature check"}


class _Refused(Exception):
    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status

    def answer(self) -> Response:
        return JSONResponse({"error": str(self)}, status_code=self.status)


class _Who(NamedTuple):
    """The holder of a ticket."""

    room: str
    name: str
    sub: str
    jti: str

    @classmethod
    def of(cls, claims: dict[str, Any]) -> _Who:
        return cls(claims["room"], claims["name"], claims["sub"], claims["jti"])


def _check(room: Any, sub: Any, name: Any) -> None:
    for what, text, least in (("room", room, 1), ("sub", sub, 0), ("name", name, 0)):
        if not isinstance(text, str) or not least <= len(text) <= 128:
            raise ValueError(f"{what} must be a text of {least} to 128 characters")


def _number(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        raise _Refused(400, "since is a number") from None


def _bearer(request: Request) -> str:
    scheme, _, ticket = request.headers.get("authorization", "").partition(" ")
    return ticket if scheme.lower() == "bearer" else ""


class Rtc:
    """Calls of one app. ``attach`` makes it."""

    def __init__(self, ch: Any, config: RtcConfig) -> None:
        registry = ch.registry
        self.config, self.path = config, f"{ch.config.path}/calls"
        # First of all: it raises when the Channel is not mounted yet.
        self._budget = rate_limiter(registry, "calls", rate_per_minute=config.rate_per_minute, burst=config.rate_burst)
        self._revocations = registry.revocations
        self._tickets = self._revocations.add_kind("ux-rtc", max_age=config.ticket_max_age)
        self._key = hmac.new(ch.config.secret.encode(), b"ux-rtc-peer", hashlib.sha256).digest()
        self._livekit: LiveKit | None = None
        if config.livekit_url:
            prefix = f"{self._hash('livekit', self.path)[:12]}-"  # another app may use the same server
            self._livekit = LiveKit(config.livekit_url, config.livekit_key, config.livekit_secret, prefix=prefix)
            self._livekit_tickets = self._revocations.add_kind(
                "ux-rtc-livekit", max_age=config.ticket_max_age, on_revoke=self._put_out
            )
        limits = {"max_peers": config.max_peers, "peer_ttl_s": config.peer_ttl_s}
        shared = bool(registry.redis_url)
        self.rooms = (
            RedisRooms(registry.redis_url, prefix=f"{registry.redis_prefix}:calls:{ch.config.path}", **limits)
            if shared else MemoryRooms(**limits)
        )
        registry.keep("call rooms", self.rooms, shared=shared)
        self._may_wait = [self.rooms] if shared else []

    def ticket(self, room: str, *, sub: str = "", name: str = "") -> str:
        """Lets one person into ``room``, with up to three tabs. **Who may have it, you decide before you call this.**

        ``sub`` is your id of the person: their limits count for all their tickets, and
        ``ch.revoke_subject(sub)`` ends their calls. ``name`` is what the others in the room see.
        All three are readable in the ticket.
        """
        _check(room, sub, name)
        return self._tickets.sign(sub, room=room, name=name)

    def livekit_ticket(self, room: str, *, sub: str = "", name: str = "", publish: bool = False) -> str:
        """The same for a call over the LiveKit server of the config. It does not open the other rooms.

        Only with ``publish`` may the person send sound, picture and messages. They are in a room
        once: a second tab takes the place of the first. ``ch.revoke_subject(sub)`` puts them out.
        """
        if self._livekit is None:
            raise RuntimeError("set livekit_url, livekit_key and livekit_secret in RtcConfig first")
        _check(room, sub, name)
        if not isinstance(publish, bool):
            raise ValueError("publish must be True or False")
        # When it was signed: after a revoke it tells who came with an old ticket from who signed in anew.
        return self._livekit_tickets.sign(sub, room=room, name=name, publish=publish, at=repr(time.time()))

    def _put_out(self, claims: dict[str, Any]) -> None:
        assert self._livekit
        who = _Who(claims.get("room", ""), "", claims["sub"], claims.get("jti", ""))
        self._livekit.put_out(self._person(who), at=claims.get("at"))

    def _peer(self, who: _Who, tab: Any) -> str:
        """The id of a browser tab in its room. Only the server can make it, so nobody can take that of another.

        Without a ``sub`` it hangs on ``tab`` alone, which is random and which the others never see:
        a new ticket must not make a new peer.
        """
        if not isinstance(tab, str) or not _TAB.fullmatch(tab):
            raise _Refused(400, "tab is 32 to 64 letters, digits, _ or -")
        return self._hash("peer", who.room, who.sub, tab)

    def _person(self, who: _Who) -> str:
        """Whose limits count. Without a ``sub`` each ticket is a person."""
        return self._hash("sub", who.sub) if who.sub else self._hash("ticket", who.jti)

    def _hash(self, *parts: str) -> str:
        text = "".join(f"{len(part)}:{part}" for part in parts)
        return hmac.new(self._key, text.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:32]

    async def _spend(self, who: _Who, lane: str) -> None:
        try:
            allowed = await off_loop([self._budget], self._budget.allow, self._person(who), lane=lane)
        except Exception as error:  # its text can hold the address of the Redis
            _log.error("the budget of calls cannot be read: %s", type(error).__name__)
            raise _Refused(503, "try again later") from None
        if not allowed:
            raise _Refused(429, "too many messages")

    async def _claims(self, tickets: Any, ticket: str) -> dict[str, Any]:
        try:
            claims = await off_loop([self._revocations], tickets.read, ticket, lane="connect")
        except PermissionError as error:
            raise _Refused(401, str(error)) from None
        except Exception as error:
            _log.error("a ticket cannot be checked: %s", type(error).__name__)
            raise _Refused(503, "try again later") from None
        await self._spend(_Who.of(claims), "connect")
        return claims

    async def _who(self, ticket: str) -> _Who:
        return _Who.of(await self._claims(self._tickets, ticket))

    async def _rooms(self, call: Any, *args: Any, **options: Any) -> Any:
        """In a thread if it may wait, and to its end: an ``enter`` that goes on after the ``leave`` would come back."""

        def run() -> Any:
            return call(*args, **options)

        try:
            return await off_loop(self._may_wait, run, lane="stream", to_end=True)
        except (RoomFull, Replaced) as error:
            raise _Refused(409, str(error)) from None
        except NotInRoom as error:
            raise _Refused(404, str(error)) from None
        except ValueError as error:
            raise _Refused(400, str(error)) from None
        except Exception as error:
            _log.error("the rooms cannot be reached: %s", type(error).__name__)
            raise _Refused(503, "try again later") from None

    async def _access(self, request: Request) -> Response | None:
        try:
            request.state.rtc_who = await self._who(_bearer(request))
        except _Refused as refused:
            return refused.answer()
        return None

    async def _livekit_access(self, request: Request) -> Response | None:
        try:
            request.state.rtc_claims = await self._claims(self._livekit_tickets, _bearer(request))
        except _Refused as refused:
            return refused.answer()
        return None

    async def _livekit_call(self, request: Request, _body: dict[str, Any], _address: str | None) -> Response:
        assert self._livekit
        claims = request.state.rtc_claims
        token = self._livekit.join_token(
            self._hash("room", claims["room"]), self._person(_Who.of(claims)),
            name=claims["name"], publish=claims["publish"], at=claims["at"],
        )
        return JSONResponse({"url": self._livekit.url, "token": token}, headers={"Cache-Control": "no-store"})

    async def _call(self, request: Request, body: dict[str, Any], _address: str | None) -> Response:
        """For a browser whose WebSocket does not get through."""
        who, op = request.state.rtc_who, body.get("op")
        try:
            peer = self._peer(who, body.get("tab"))
            if op == "enter":
                news = await self._enter(who, peer, conn="", since=_number(body.get("since")))
                return JSONResponse(news, headers={"Cache-Control": "no-store"})
            if op == "signal":
                to, kind = str(body.get("to")), body.get("kind")
                await self._rooms(self.rooms.signal, who.room, peer, to, kind, body.get("payload"))
            elif op == "leave":
                await self._rooms(self.rooms.leave, who.room, peer, conn="")
            else:
                raise _Refused(400, "op is enter, signal or leave")
        except _Refused as refused:
            return refused.answer()
        return JSONResponse({})

    async def _enter(self, who: _Who, peer: str, **options: Any) -> dict[str, Any]:
        """What a browser gets. With the ICE servers each time: a password for TURN is short-lived, a call is not."""
        person = self._person(who)
        found = await self._rooms(self.rooms.enter, who.room, peer, person=person, name=who.name, **options)
        return {"peer": peer, "peers": found[0], "signals": found[1], "iceServers": self.ice_servers(who)}

    def ice_servers(self, who: _Who) -> list[dict[str, Any]]:
        config = self.config
        servers: list[dict[str, Any]] = [{"urls": list(config.stun_urls)}] if config.stun_urls else []
        if config.turn_urls:
            # What coturn calls the TURN REST API: a name with its end, signed with the shared secret.
            # The person is a hash there, since the name goes over the network in clear.
            name = f"{int(time.time()) + config.turn_ttl_s}:{self._person(who)}"
            password = base64.b64encode(hmac.new(config.turn_secret.encode(), name.encode(), hashlib.sha1).digest())
            servers.append({"urls": list(config.turn_urls), "username": name, "credential": password.decode()})
        return servers

    async def _socket_access(self, request: HTTPConnection) -> str:
        """A browser cannot send a header with a WebSocket, so here the ticket is in the address."""
        ticket = request.query_params.get("ticket", "")
        try:
            request.state.rtc_who = await self._who(ticket)
        except _Refused as refused:
            raise PermissionError(str(refused)) from None
        return ticket

    async def _socket(self, socket: Any, _address: str | None) -> None:
        who = socket.request.state.rtc_who
        # The first message says which tab it is: that is a secret, and an address gets into logs.
        try:
            async with asyncio.timeout(_HELLO_S):
                hello = await anext(aiter(socket), {})
            peer, since = self._peer(who, hello.get("tab")), _number(hello.get("since"))
        except (TimeoutError, _Refused):
            await socket.close(1008, "the first message says the tab")
            return
        conn, news, loop = secrets.token_hex(8), asyncio.Event(), asyncio.get_running_loop()
        shown: list[dict[str, Any]] | None = None

        def wake() -> None:  # from any thread
            with contextlib.suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(news.set)

        async def show() -> None:
            nonlocal since, shown
            take = True
            while True:
                news.clear()
                try:
                    found = await self._enter(who, peer, conn=conn, since=since, take=take)
                except _Refused as refused:
                    # The browser asks the POST route then, which can say why.
                    await socket.close(1013, str(refused))
                    return
                take = False
                if found["signals"] or found["peers"] != shown:
                    shown = found["peers"]
                    await socket.send(found)
                    since = max([since, *(signal["id"] for signal in found["signals"])])
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(news.wait(), self.config.peer_ttl_s / 3)

        async def hear() -> bool:
            """True if the browser says that it leaves. A line that only breaks is not that: the call goes on without it."""
            nonlocal shown
            async for message in socket:
                if message.get("op") == "leave":
                    return True
                try:
                    await self._spend(who, "stream")
                    if message.get("op") == "look":  # for a new password for TURN
                        shown = None
                        news.set()
                        continue
                    to, kind = str(message.get("to")), message.get("kind")
                    await self._rooms(self.rooms.signal, who.room, peer, to, kind, message.get("payload"))
                except _Refused as refused:
                    await socket.send({"error": str(refused), "status": refused.status})
            return False

        async def out() -> bool:
            heard = tasks[1]
            if heard.done() and not heard.cancelled() and not heard.exception() and heard.result():
                return True
            ticket = socket.request.query_params["ticket"]
            return await off_loop([self._revocations], self._revocations.is_revoked, ticket, lane="stream", to_end=True)

        stop = self.rooms.listen(who.room, peer, wake)
        tasks = [asyncio.ensure_future(show()), asyncio.ensure_future(hear())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop()
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks)
            with contextlib.suppress(Exception):  # without this it is out after peer_ttl_s
                if await out():
                    await self._rooms(self.rooms.leave, who.room, peer, conn=conn)
        for task in done:
            if error := task.exception():
                raise error


def attach(app: Any, ch: Any, config: RtcConfig | None = None) -> Rtc:
    """Turns calls on: the routes under ``{path of the Channel}/calls``. Without ``config``, from ``UX_RTC_*``."""
    rtc = Rtc(ch, config or RtcConfig.from_env())
    registry = ch.registry
    add_route(app, registry, "/calls", rtc._call, access=rtc._access, max_bytes=64_000, without=_OFF)
    add_socket(app, registry, "/calls/ws", rtc._socket, access=rtc._socket_access, without=_OFF)
    if rtc._livekit:
        add_route(
            app, registry, "/calls/livekit", rtc._livekit_call, access=rtc._livekit_access, max_bytes=1000, without=_OFF
        )
    return rtc

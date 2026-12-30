"""Calls over LiveKit, against a small server that stands for it and checks each token as LiveKit does."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import threading
import time

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from ux_channel import Channel, ChannelConfig

import ux_rtc
from tests.conftest import SECRET, until
from ux_rtc import RtcConfig, livekit

PATH = "/ux-channel/calls"
KEY, LK_SECRET = "APItest", "a-secret-of-livekit-0123456789abcdef"
CLOUD = {"livekit_url": "wss://calls.example", "livekit_key": KEY, "livekit_secret": LK_SECRET}


def read(token: str) -> dict:
    """The claims, if the token is signed with the secret of LiveKit and valid now."""
    head, body, signature = token.split(".")
    right = hmac.new(LK_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(signature + "==") == right
    header, claims = (json.loads(base64.urlsafe_b64decode(part + "==")) for part in (head, body))
    assert (header["alg"], claims["iss"]) == ("HS256", KEY)
    assert claims["nbf"] <= time.time() <= claims["exp"] <= time.time() + 60
    return claims


class FakeLiveKit:
    def __init__(self) -> None:
        self.rooms: dict[str, dict[str, dict]] = {}
        self.asked: list[str] = []
        self.wrong: list[BaseException] = []
        self.broken: set[str] = set()  # methods, or rooms
        self.slow: set[str] = set()  # rooms that do not answer
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                method = self.path.removeprefix("/lk/twirp/livekit.RoomService/")
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                try:
                    grant = read(self.headers["Authorization"].removeprefix("Bearer "))["video"]
                    assert grant == ({"roomList": True} if method == "ListRooms" else {"roomAdmin": True, "room": body["room"]})
                    status, answer = fake.answer(method, body)
                except Exception as error:
                    fake.wrong.append(error)
                    status, answer = 401, {}
                fake.asked.append(method)
                while body.get("room") in fake.slow:
                    time.sleep(0.02)
                text = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text)

            def log_message(self, *_: object) -> None: ...

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *_: None  # who asked did not wait for the slow answer
        self.url = f"ws://127.0.0.1:{self.server.server_port}/lk"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, method: str, body: dict) -> tuple[int, dict]:
        if {method, body.get("room")} & self.broken:
            return 500, {"msg": LK_SECRET}
        if method == "ListRooms":
            return 200, {"rooms": [{"name": name} for name in self.rooms]}
        people = self.rooms.get(body["room"])
        if people is None:
            return 404, {"code": "not_found"}
        if method == "ListParticipants":
            return 200, {"participants": list(people.values())}
        assert method == "RemoveParticipant" and abs(body["revoke_token_ts"] - time.time()) < 60
        return (200, {}) if people.pop(body["identity"], None) else (404, {})

    def join(self, token: str) -> tuple[str, str]:
        """As a browser does it. Who has the same identity is replaced."""
        claims = read(token)
        room, person = claims["video"]["room"], claims["sub"]
        self.rooms.setdefault(room, {})[person] = {"identity": person, "name": claims["name"], "metadata": claims["metadata"]}
        return room, person

    def later(self, monkeypatch, seconds: int) -> None:
        """The clock jumps while a request is answered: no token is on its way then, which could be too old after it."""
        real, answer, jumped = time.time, self.answer, threading.Event()

        def jump(method: str, body: dict) -> tuple[int, dict]:
            jumped.set()
            return answer(method, body)

        monkeypatch.setattr(time, "time", lambda: real() + seconds * jumped.is_set())
        monkeypatch.setattr(self, "answer", jump)
        until(jumped.is_set, "the clock jumped")

    def sweeps(self) -> int:
        return self.asked.count("ListRooms")


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(livekit, "EVERY_S", 0.02)
    monkeypatch.setattr(livekit, "PAUSE_S", 0)
    fake = FakeLiveKit()
    yield fake
    monkeypatch.setattr(livekit, "EVERY_S", 60)
    fake.server.shutdown()
    fake.server.server_close()
    assert not fake.wrong


class Site:
    def __init__(self, path: str = "/ux-channel", **config) -> None:
        self.app = FastAPI()
        settings = ChannelConfig.development(secret=SECRET, allow_memory_stores=True, path=path)
        self.ch = Channel.boot(self.app, config=settings)
        self.rtc = ux_rtc.attach(self.app, self.ch, RtcConfig(**config))
        self.http = TestClient(self.app)
        self.path = f"{path}/calls"

    def ask(self, ticket: str, **headers: str):
        headers = {"X-Channel": "1", "Authorization": f"Bearer {ticket}", **headers}
        return self.http.post(f"{self.path}/livekit", json={}, headers=headers)

    def token(self, room: str = "hall", **given) -> str:
        answer = self.ask(self.rtc.livekit_ticket(room, **given))
        assert answer.status_code == 200, answer.text
        return answer.json()["token"]


@pytest.fixture
def cloud():
    return Site(**CLOUD)


@pytest.fixture
def site(fake):
    return Site(livekit_url=fake.url, livekit_key=KEY, livekit_secret=LK_SECRET)


# --- getting in --------------------------------------------------------------


@pytest.mark.parametrize("publish", [True, False])
def test_the_token_names_every_right(cloud, publish):
    answer = cloud.ask(cloud.rtc.livekit_ticket("hall", sub="ann", name="Ann", publish=publish))
    assert answer.json()["url"] == CLOUD["livekit_url"] and answer.headers["cache-control"] == "no-store"
    claims = read(answer.json()["token"])
    room = claims["video"].pop("room")
    assert claims["video"] == {
        "roomJoin": True, "canSubscribe": True, "canPublish": publish, "canPublishData": publish,
        "canUpdateOwnMetadata": False,
    }
    assert claims["name"] == "Ann"
    assert "hall" not in room and "ann" not in claims["sub"]


def test_who_gives_no_right_to_send_gives_none(cloud):
    assert read(cloud.token())["video"]["canPublish"] is False


def test_room_and_person_are_the_same_only_for_the_same(cloud):
    def where(token: str) -> tuple[str, str]:
        return read(token)["video"]["room"], read(token)["sub"]

    ann = where(cloud.token(sub="ann"))
    assert where(cloud.token(sub="ann")) == ann
    assert where(cloud.token("other", sub="ann"))[0] != ann[0]
    assert where(cloud.token(sub="bob"))[1] != ann[1]
    assert where(cloud.token())[1] != where(cloud.token())[1]  # two guests
    assert where(Site("/other", **CLOUD).token(sub="ann"))[0] != ann[0]


def test_only_a_ticket_for_livekit_opens_it_and_it_opens_nothing_else(cloud, monkeypatch):
    ticket = cloud.rtc.livekit_ticket("hall", sub="ann")
    for wrong in ("", "x", cloud.rtc.ticket("hall", sub="ann"), cloud.ch.sign_push("orders", sub="ann")):
        assert cloud.ask(wrong).status_code == 401
    body = {"op": "enter", "tab": "x" * 32}
    enter = cloud.http.post(PATH, json=body, headers={"X-Channel": "1", "Authorization": f"Bearer {ticket}"})
    assert enter.status_code == 401
    assert cloud.ask(ticket, **{"X-Channel": ""}).status_code == 403
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 302)
    assert cloud.ask(ticket).json() == {"error": "ticket expired"}


def test_a_person_has_a_budget():
    site = Site(**CLOUD, rate_per_minute=1, rate_burst=2)
    ticket = site.rtc.livekit_ticket("hall", sub="ann")
    assert [site.ask(ticket).status_code for _ in range(3)] == [200, 200, 429]
    assert site.ask(site.rtc.livekit_ticket("hall", sub="bob")).status_code == 200


def test_without_a_server_there_is_no_route_and_no_ticket():
    site = Site()
    assert site.ask("x").status_code == 404
    with pytest.raises(RuntimeError, match="livekit_url"):
        site.rtc.livekit_ticket("hall")


@pytest.mark.parametrize("given", [{"room": ""}, {"sub": 7}, {"name": "x" * 129}, {"publish": "no"}])
def test_a_ticket_needs_sensible_values(cloud, given):
    with pytest.raises(ValueError):
        cloud.rtc.livekit_ticket(**{"room": "hall", **given})


@pytest.mark.parametrize("wrong", [
    {"livekit_secret": ""}, {"livekit_url": ""}, {"livekit_url": "ws://calls.example"},
    {"livekit_url": "https://calls.example"}, {"livekit_url": "wss://"},
    {"livekit_url": "wss://calls.example:x"}, {"livekit_url": "wss://calls.example:70000"},
    {"livekit_url": "wss://ann:pw@calls.example"},
])
def test_the_settings_are_checked(wrong):
    with pytest.raises(ValueError, match="livekit_url"):
        RtcConfig(**{**CLOUD, **wrong})


def test_the_secret_does_not_show():
    assert LK_SECRET not in repr(RtcConfig(**CLOUD))


# --- putting out -------------------------------------------------------------


def test_who_is_signed_out_leaves_every_room_of_this_app(site, fake):
    ann, too, bob = (fake.join(site.token(*room, sub=sub)) for room, sub in ((["hall"], "ann"), (["bar"], "ann"), (["hall"], "bob")))
    fake.rooms["of-another-app"] = {ann[1]: {"identity": ann[1]}}
    site.ch.revoke_subject("ann")
    until(lambda: ann[1] not in fake.rooms[ann[0]] and too[1] not in fake.rooms[too[0]], "ann was put out")
    assert bob[1] in fake.rooms[bob[0]]
    assert fake.rooms["of-another-app"]


def test_who_comes_back_with_an_old_token_is_put_out_again(site, fake):
    token = site.token(sub="ann")
    room, person = fake.join(token)
    site.ch.revoke_subject("ann")
    for _ in range(3):
        until(lambda: person not in fake.rooms[room], "ann was put out")
        fake.join(token)
    until(lambda: person not in fake.rooms[room], "ann was put out")


def test_who_signs_in_again_stays(site, fake, monkeypatch):
    site.ch.revoke_subject("ann")
    fake.later(monkeypatch, 6)
    room, person = fake.join(site.token(sub="ann"))
    before = fake.sweeps()
    until(lambda: fake.sweeps() > before + 2, "it looked again")
    assert person in fake.rooms[room]


def test_one_ticket_puts_out_only_who_came_with_it(site, fake):
    old, new = (site.rtc.livekit_ticket("hall", sub="ann"), site.rtc.livekit_ticket("bar", sub="ann"))
    guest = site.rtc.livekit_ticket("hall")
    (hall, ann), (bar, _), (_, nobody) = (fake.join(site.ask(ticket).json()["token"]) for ticket in (old, new, guest))
    site.ch.revoke_ticket(old)
    until(lambda: ann not in fake.rooms[hall], "the old ticket is out")
    site.ch.revoke_ticket(guest)
    until(lambda: nobody not in fake.rooms[hall], "the guest is out")
    assert ann in fake.rooms[bar]


def test_a_server_that_is_away_is_asked_again(site, fake, caplog):
    room, person = fake.join(site.token(sub="ann"))
    fake.broken.add("ListRooms")
    site.ch.revoke_subject("ann")
    until(lambda: fake.sweeps() > 1, "it asked again")
    assert person in fake.rooms[room]
    fake.broken.clear()
    until(lambda: person not in fake.rooms[room], "ann was put out")
    assert "cannot be reached" in caplog.text
    assert LK_SECRET not in caplog.text


def test_one_broken_room_does_not_keep_the_others(site, fake):
    (bad, person), (good, _) = (fake.join(site.token(room, sub="ann")) for room in ("one", "two"))
    fake.broken.add(bad)
    site.ch.revoke_subject("ann")
    until(lambda: person not in fake.rooms[good], "ann left the other room")
    fake.broken.clear()
    until(lambda: person not in fake.rooms[bad], "ann left this one too")


def test_a_room_that_does_not_answer_does_not_keep_the_others(site, fake, monkeypatch):
    monkeypatch.setattr(livekit, "_TIMEOUT_S", 0.3)
    (slow, person), (good, _) = (fake.join(site.token(room, sub="ann")) for room in ("one", "two"))
    fake.slow.add(slow)
    site.ch.revoke_subject("ann")
    until(lambda: person not in fake.rooms[good], "ann left the room after it")
    fake.slow.clear()
    until(lambda: person not in fake.rooms[slow], "ann left this one too")


def test_who_comes_back_after_hours_is_put_out_too(site, fake, monkeypatch):
    """LiveKit gives a new token at each visit, with the time of the first ticket in it."""
    room, person = fake.join(site.token(sub="ann"))
    came = fake.rooms[room][person]
    site.ch.revoke_subject("ann")
    until(lambda: person not in fake.rooms[room], "ann was put out")
    fake.later(monkeypatch, 7200)
    before = fake.sweeps()
    until(lambda: fake.sweeps() > before + 2, "it looks still")
    fake.rooms[room][person] = came
    until(lambda: person not in fake.rooms[room], "ann was put out again")


def test_many_who_leave_at_once_are_one_look(site, fake, monkeypatch):
    monkeypatch.setattr(livekit, "PAUSE_S", 60)
    site.ch.revoke_subject("ann")
    until(lambda: fake.sweeps() == 1, "it looked")
    for n in range(20):
        site.ch.revoke_subject(f"guest {n}")
    time.sleep(0.3)  # for a second look, which must not come
    assert fake.sweeps() == 1

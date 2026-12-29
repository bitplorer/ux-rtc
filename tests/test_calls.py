"""The routes: who gets in, with what, and what an answer may say."""
from __future__ import annotations

import base64
import hashlib
import hmac
import contextlib
import logging
import time

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from ux_channel import Channel, ChannelConfig

import ux_rtc
from tests.conftest import SECRET
from ux_rtc import RtcConfig, calls

PATH = "/ux-channel/calls"
TAB, OTHER_TAB = "tab-one-" + "x" * 24, "tab-two-" + "x" * 24
OFFER = {"type": "offer", "sdp": "v=0"}


class Site:
    def __init__(self, **config) -> None:
        self.app = FastAPI()
        self.ch = Channel.boot(self.app, config=ChannelConfig.development(secret=SECRET, allow_memory_stores=True))
        self.rtc = ux_rtc.attach(self.app, self.ch, RtcConfig(**config))
        self.http = TestClient(self.app)

    def post(self, ticket: str | None, tab: str = TAB, **body):
        headers = {"X-Channel": "1", **({"Authorization": f"Bearer {ticket}"} if ticket is not None else {})}
        return self.http.post(PATH, json={"tab": tab, **body}, headers=headers)

    def enter(self, ticket: str, tab: str = TAB, **body) -> dict:
        answer = self.post(ticket, tab=tab, op="enter", **body)
        assert answer.status_code == 200, answer.text
        return answer.json()

    @contextlib.contextmanager
    def socket(self, ticket: str, tab: str = TAB):
        with self.http.websocket_connect(f"{PATH}/ws", params={"ticket": ticket}) as socket:
            socket.send_json({"tab": tab, "since": 0})
            yield socket


@pytest.fixture
def site():
    return Site()


# --- who gets in -------------------------------------------------------------


def test_nobody_gets_in_without_a_ticket_for_calls(site):
    other = site.ch.registry.revocations.add_kind("other", max_age=60).sign("ann", room="lobby", name="")
    changed = site.rtc.ticket("lobby")[:-2] + "xx"
    for ticket in (None, "", "x", other, changed):
        assert site.post(ticket, op="enter").status_code == 401
        with pytest.raises(WebSocketDisconnect) as refused, site.socket(ticket or ""):
            pass
        assert refused.value.code == 1008


def test_an_old_ticket_lets_nobody_in(site, monkeypatch):
    ticket = site.rtc.ticket("lobby")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 302)
    answer = site.post(ticket, op="enter")
    assert (answer.status_code, answer.json()) == (401, {"error": "ticket expired"})


def test_a_ticket_in_the_address_is_none_for_post(site):
    answer = site.http.post(PATH, params={"ticket": site.rtc.ticket("lobby")}, json={}, headers={"X-Channel": "1"})
    assert answer.status_code == 401


def test_a_page_of_another_site_cannot_post(site):
    answer = site.http.post(PATH, json={}, headers={"Authorization": f"Bearer {site.rtc.ticket('lobby')}"})
    assert answer.status_code == 403


def test_the_ticket_says_the_room_and_the_name(site):
    site.enter(site.rtc.ticket("lobby", sub="ann", name="Ann"), room="other", name="Bob")
    found = site.enter(site.rtc.ticket("lobby", sub="bob"), tab=OTHER_TAB)
    assert sorted(peer["name"] for peer in found["peers"]) == ["", "Ann"]
    assert len(site.enter(site.rtc.ticket("other"))["peers"]) == 1


@pytest.mark.parametrize("given", [{"room": ""}, {"room": None}, {"room": "x" * 129}, {"sub": 7}, {"name": "x" * 129}])
def test_a_ticket_needs_sensible_values(site, given):
    with pytest.raises(ValueError):
        site.rtc.ticket(**{"room": "lobby", **given})


# --- which peer one is -------------------------------------------------------


def test_nobody_can_be_the_peer_of_another(site):
    ann = site.enter(site.rtc.ticket("lobby", sub="ann"))["peer"]
    assert site.enter(site.rtc.ticket("lobby", sub="ann"))["peer"] == ann  # a new ticket, the same tab
    others = [
        site.enter(site.rtc.ticket("lobby", sub="ann"), tab=OTHER_TAB)["peer"],
        site.enter(site.rtc.ticket("lobby", sub="bob"))["peer"],
        site.enter(site.rtc.ticket("lobby"))["peer"],
        site.enter(site.rtc.ticket("elsewhere"))["peer"],
        site.enter(site.rtc.ticket("elsewhere", sub="ann"))["peer"],
    ]
    assert len({ann, *others}) == 6


def test_a_new_ticket_keeps_the_peer_of_a_guest(site):
    guest = site.enter(site.rtc.ticket("lobby"))
    again = site.enter(site.rtc.ticket("lobby"))
    assert again["peers"] == guest["peers"]


def test_signals_go_to_the_named_peer_only(site):
    tickets = {name: site.rtc.ticket("lobby", sub=name) for name in ("ann", "bob", "cy")}
    peers = {name: site.enter(ticket)["peer"] for name, ticket in tickets.items()}
    sent = site.post(tickets["ann"], op="signal", to=peers["bob"], kind="offer", payload=OFFER, **{"from": peers["cy"]})
    assert sent.status_code == 200
    signal = site.enter(tickets["bob"])["signals"][0]
    assert (signal["from"], signal["kind"], signal["payload"]) == (peers["ann"], "offer", OFFER)
    assert site.enter(tickets["cy"])["signals"] == []


def test_a_ticket_of_another_room_reaches_nobody_here(site):
    bob = site.enter(site.rtc.ticket("lobby", sub="bob"))["peer"]
    ann = site.rtc.ticket("other", sub="ann")
    site.enter(ann)
    assert site.post(ann, op="signal", to=bob, kind="offer", payload=OFFER).status_code == 404


@pytest.mark.parametrize(
    "body",
    [{"op": "x"}, {}, {"op": "enter", "tab": "short"}, {"op": "enter", "tab": 7}, {"op": "enter", "tab": "x" * 65}, {"op": "enter", "tab": "x" * 31},
     {"op": "enter", "tab": "a b " * 8}, {"op": "enter", "since": "x"}, {"op": "enter", "since": [1]},
     {"op": "signal", "kind": "x"}],
)
def test_a_wrong_body_is_a_400(site, body):
    assert site.post(site.rtc.ticket("lobby"), **body).status_code == 400


def test_leave_empties_the_room(site):
    ann, bob = site.rtc.ticket("lobby", sub="ann"), site.rtc.ticket("lobby", sub="bob")
    site.enter(ann)
    site.enter(bob)
    assert site.post(ann, op="leave").status_code == 200
    assert len(site.enter(bob)["peers"]) == 1


# --- limits ------------------------------------------------------------------


def test_a_person_has_one_budget_for_all_tickets_and_another_has_their_own():
    site = Site(rate_per_minute=1, rate_burst=2)
    codes = [site.post(site.rtc.ticket("lobby", sub="ann"), op="enter").status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    site.enter(site.rtc.ticket("lobby", sub="bob"))


def test_the_socket_spends_the_same_budget():
    site = Site(rate_per_minute=1, rate_burst=2)
    with site.socket(site.rtc.ticket("lobby")) as socket:
        socket.receive_json()
        socket.send_json({"to": "nobody", "kind": "ice", "payload": None})
        assert socket.receive_json() == {"error": "not in the room", "status": 404}
        socket.send_json({"to": "nobody", "kind": "ice", "payload": None})
        assert socket.receive_json() == {"error": "too many messages", "status": 429}


def test_a_full_room_is_a_409():
    site = Site(max_peers=2)
    for name in ("ann", "bob"):
        site.enter(site.rtc.ticket("lobby", sub=name))
    refused = site.post(site.rtc.ticket("lobby"), op="enter")
    assert (refused.status_code, list(refused.json())) == (409, ["error"])  # and no password for TURN
    with site.socket(site.rtc.ticket("lobby")) as socket, pytest.raises(WebSocketDisconnect) as refused:
        socket.receive_json()
    assert refused.value.code == 1013


# --- the socket --------------------------------------------------------------


def test_the_socket_tells_news_at_once_and_a_signal_only_once(site):
    with site.socket(site.rtc.ticket("lobby", sub="ann")) as ann:
        me = ann.receive_json()
        assert [peer["id"] for peer in me["peers"]] == [me["peer"]]
        with site.socket(site.rtc.ticket("lobby", sub="bob")) as bob:
            other = bob.receive_json()["peer"]
            assert len(ann.receive_json()["peers"]) == 2
            for kind in ("offer", "answer"):
                bob.send_json({"to": me["peer"], "kind": kind, "payload": OFFER})
                assert [(s["from"], s["kind"]) for s in ann.receive_json()["signals"]] == [(other, kind)]
            bob.send_json({"op": "leave"})
            assert [peer["id"] for peer in ann.receive_json()["peers"]] == [me["peer"]]


def test_a_socket_that_only_breaks_does_not_leave(site):
    ticket = site.rtc.ticket("lobby", sub="ann")
    with site.socket(ticket) as socket:
        peer = socket.receive_json()["peer"]
    assert peer in [one["id"] for one in site.enter(site.rtc.ticket("lobby", sub="bob"))["peers"]]


@pytest.mark.parametrize("how", ["subject", "ticket"])
def test_a_revoke_ends_the_socket_and_the_ticket(site, how):
    ticket = site.rtc.ticket("lobby", sub="ann")
    with site.socket(ticket) as socket:
        socket.receive_json()
        site.ch.revoke_subject("ann") if how == "subject" else site.ch.revoke_ticket(ticket)
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert site.post(ticket, op="enter").json() == {"error": "ticket revoked"}
    assert len(site.enter(site.rtc.ticket("lobby", sub="bob"))["peers"]) == 1


def test_the_new_socket_of_a_tab_replaces_the_old_one(site):
    ticket, bob = site.rtc.ticket("lobby", sub="ann"), site.rtc.ticket("lobby", sub="bob")
    with site.socket(ticket) as old:
        old.receive_json()
        with site.socket(ticket) as new:
            new.receive_json()
            with pytest.raises(WebSocketDisconnect):
                old.receive_json()
            assert len(site.enter(bob)["peers"]) == 2
            assert len(new.receive_json()["peers"]) == 2
            new.send_json({"op": "leave"})
            with pytest.raises(WebSocketDisconnect):
                new.receive_json()
    assert len(site.enter(bob)["peers"]) == 1


def test_a_socket_that_does_not_say_its_tab_is_closed(site, monkeypatch):
    monkeypatch.setattr(calls, "_HELLO_S", 0.05)
    for say in (None, {"tab": "short"}, {}):
        with site.http.websocket_connect(f"{PATH}/ws", params={"ticket": site.rtc.ticket("lobby")}) as socket:
            if say is not None:
                socket.send_json(say)
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
            assert closed.value.code == 1008


# --- ICE ---------------------------------------------------------------------


def test_the_password_for_turn_is_short_lived_and_names_nobody():
    site = Site(stun_urls=("stun:s",), turn_urls=("turn:t",), turn_secret="of-coturn", turn_ttl_s=60)
    answer = site.post(site.rtc.ticket("lobby", sub="ann@example.org"), op="enter")
    stun, turn = answer.json()["iceServers"]
    assert stun == {"urls": ["stun:s"]} and turn["urls"] == ["turn:t"]
    assert answer.headers["cache-control"] == "no-store"
    end, _, person = turn["username"].partition(":")
    assert 0 < int(end) - time.time() <= 61 and person and "ann" not in person
    wanted = hmac.new(b"of-coturn", turn["username"].encode(), hashlib.sha1).digest()
    assert base64.b64decode(turn["credential"]) == wanted
    assert "of-coturn" not in answer.text + repr(site.rtc.config)


def test_an_open_socket_gets_a_new_password_also_with_an_old_ticket(monkeypatch):
    site = Site(turn_urls=("turn:t",), turn_secret="of-coturn")
    with site.socket(site.rtc.ticket("lobby")) as socket:
        first = socket.receive_json()["iceServers"][-1]["username"]
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 1000)
        socket.send_json({"op": "look"})
        second = socket.receive_json()["iceServers"][-1]["username"]
    assert int(second.partition(":")[0]) >= int(first.partition(":")[0]) + 999


# --- when something is down --------------------------------------------------


@pytest.mark.parametrize("what", ["rooms", "budget"])
def test_an_error_of_a_store_says_nothing_about_it(site, monkeypatch, caplog, what):
    def down(*_args, **_options):
        raise ConnectionError("redis://:password@host")

    ticket = site.rtc.ticket("lobby")
    target = (site.rtc.rooms, "enter") if what == "rooms" else (type(site.rtc._budget), "allow")
    monkeypatch.setattr(*target, down)
    with caplog.at_level(logging.DEBUG):
        answer = site.post(ticket, op="enter")
    assert (answer.status_code, answer.json()) == (503, {"error": "try again later"})
    assert "password" not in caplog.text and "ConnectionError" in caplog.text


# --- more than one worker ----------------------------------------------------


def test_workers_with_a_redis_share_their_calls(fake_redis, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://x")
    one, two = Site(), Site()
    # A Lua script of ux-channel, which fakeredis cannot run. ux-channel tests it.
    monkeypatch.setattr(type(one.rtc._budget), "allow", lambda *_args, **_options: True)
    ann = one.rtc.ticket("lobby", sub="ann")
    assert one.ch.registry.kept["call rooms"][1] is True
    try:
        with one.socket(ann) as socket:
            me = socket.receive_json()["peer"]
            bob = two.rtc.ticket("lobby", sub="bob")
            other = two.enter(bob)["peer"]
            assert len(socket.receive_json()["peers"]) == 2
            two.post(bob, op="signal", to=me, kind="offer", payload=OFFER)
            assert socket.receive_json()["signals"][0]["from"] == other
        two.ch.revoke_subject("ann")
        assert one.post(ann, op="enter").status_code == 401
    finally:
        one.rtc.rooms.close()
        two.rtc.rooms.close()


# --- the app -----------------------------------------------------------------


def test_the_doctor_knows_that_rooms_in_memory_are_for_one_worker(site):
    assert site.ch.registry.kept["call rooms"] == (site.rtc.rooms, False)


def test_calls_are_turned_on_once(site):
    with pytest.raises(ValueError):
        ux_rtc.attach(site.app, site.ch)


def test_settings_from_the_environment():
    config = RtcConfig.from_env(
        {"UX_RTC_MAX_PEERS": "4", "UX_RTC_TURN_URLS": "turn:a, turns:b", "UX_RTC_TURN_SECRET": "s", "UX_RTC_STUN_URLS": ""}
    )
    assert (config.max_peers, config.turn_urls, config.turn_secret) == (4, ("turn:a", "turns:b"), "s")
    assert config.stun_urls == RtcConfig().stun_urls
    with pytest.raises(ValueError, match="UX_RTC_MAX_PEERS"):
        RtcConfig.from_env({"UX_RTC_MAX_PEERS": "many"})


@pytest.mark.parametrize(
    "given",
    [{"max_peers": 1}, {"max_peers": "4"}, {"rate_burst": 0}, {"peer_ttl_s": True}, {"peer_ttl_s": 2},
     {"turn_urls": ("turn:t",)}, {"stun_urls": "stun:s"}],
)
def test_wrong_settings_are_refused(given):
    with pytest.raises((ValueError, TypeError)):
        RtcConfig(**given)


def test_the_script_is_in_the_package():
    assert ux_rtc.script()

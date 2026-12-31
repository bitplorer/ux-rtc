"""Two pages call each other: real tickets, real routes, real WebRTC."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from ux_channel import Channel, ChannelConfig
from ux_dom.dom import div
from ux_dom.plugins import Csp
from ux_dom.settings.document import Document

import ux_rtc
from tests.conftest import SECRET, until

NO_SOCKET = "window.WebSocket = class { static OPEN = 1; constructor() { setTimeout(() => this.onclose(), 0); } close() {} };"
KEEP_SOCKETS = """
window.sockets = [];
window.WebSocket = class extends WebSocket { constructor(...args) { super(...args); sockets.push(this); } };
"""


class Site:
    def __init__(self, serve, **config) -> None:
        self.app = FastAPI()
        self.ch = Channel.boot(self.app, config=ChannelConfig.development(secret=SECRET, allow_memory_stores=True))
        self.rtc = ux_rtc.attach(self.app, self.ch, ux_rtc.RtcConfig(stun_urls=(), **config))
        document = Document(head=[], body=[]).use(ux_rtc.script(), Csp.auto(debug=False))

        @self.app.get("/", response_class=HTMLResponse)
        def page() -> str:
            return str(document(div("call")))

        document.mount(self.app)
        self.url = serve(self.app)

    def enter(self, chrome, name: str, *, ticket: str | None = None, before: str = "", room: str = "lobby"):
        tab = chrome.open(self.url, before)
        self.join(tab, ticket or self.rtc.ticket(room, sub=name, name=name))
        return tab

    @staticmethod
    def join(tab, ticket: str) -> None:
        tab.ev(f"""(async () => {{
          window.seen = {{ peers: [], states: [], messages: [], errors: [], ended: [], streams: 0 }};
          window.room = await uxRtc.join({{
            ticket: {json.dumps(ticket)},
            onPeers: (peers) => seen.peers = peers.map((peer) => peer.name),
            onState: (id, state) => seen.states.push(state),
            onMessage: (id, message) => seen.messages.push([room.peers.find((peer) => peer.id === id).name, message]),
            onStream: (id, stream) => {{
              seen.streams++;
              if (!stream) return document.body.replaceChildren();
              const video = document.createElement("video");
              Object.assign(video, {{ srcObject: stream, muted: true, autoplay: true }});
              document.body.replaceChildren(video);
            }},
            onError: (error) => seen.errors.push(String(error)),
            onEnd: (why) => seen.ended.push(why),
          }});
        }})()""")


@pytest.fixture
def site(serve):
    return Site(serve)


def connected(*tabs) -> None:
    for tab in tabs:
        tab.until(f"[...room.links.values()].filter((l) => l.data.readyState === 'open').length === {len(tabs) - 1}")


PLAYS = "document.querySelector('video')?.videoWidth > 0 && document.querySelector('video').currentTime > 0"


@pytest.mark.parametrize("before", ["", NO_SOCKET], ids=["socket", "http"])
def test_two_pages_see_and_message_each_other(site, chrome, before):
    ann, bob = (site.enter(chrome, name, before=before) for name in ("ann", "bob"))
    connected(ann, bob)
    assert ann.ev("seen.peers") == ["bob"] and bob.ev("seen.peers") == ["ann"]
    assert ann.ev("room.send({hello: 'Zoë'})") == 1
    bob.until("seen.messages.length")
    assert bob.ev("seen.messages") == [["ann", {"hello": "Zoë"}]]

    ann.ev("room.start().then(() => 0)")
    bob.until(PLAYS)
    bob.ev("room.start().then(() => 0)")
    ann.until(PLAYS)
    assert ann.ev("seen.errors") == bob.ev("seen.errors") == []


def test_both_start_at_the_same_moment(site, chrome):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    for tab in (ann, bob):
        tab.ev("room.start(); 0")
    ann.until(PLAYS)
    bob.until(PLAYS)
    assert ann.ev("seen.errors") == bob.ev("seen.errors") == []


def test_who_comes_later_gets_the_video_and_who_stops_ends_it(site, chrome):
    ann = site.enter(chrome, "ann")
    ann.ev("room.start().then(() => 0)")
    bob, cy = site.enter(chrome, "bob"), site.enter(chrome, "cy")
    connected(ann, bob, cy)
    bob.until(PLAYS)
    cy.until(PLAYS)
    ann.ev("room.stop()")
    bob.until("!document.querySelector('video')")


def test_the_camera_goes_on_and_off_without_end(site, chrome):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    lines = "[...room.links.values()][0].pc.getTransceivers().length"
    for _ in range(8):
        ann.ev("room.start().then(() => 0)")
        bob.until(PLAYS)
        ann.ev("room.stop()")
        bob.until("!document.querySelector('video')")
        assert ann.ev(lines) == 2
    assert ann.ev("[...room.links.values()][0].pc.getSenders().every((sender) => !sender.track)")
    assert ann.ev("seen.errors") == bob.ev("seen.errors") == []


def test_another_camera_takes_the_place_of_the_first(site, chrome):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    ann.ev("room.start().then(() => 0)")
    bob.until(PLAYS)
    ann.ev("room.mute('audio')")
    ann.ev("room.start({audio: true, video: {width: 320, height: 240}}).then(() => 0)")
    bob.until("document.querySelector('video').videoWidth === 320")  # in the same element
    assert ann.ev("room.stream.getAudioTracks()[0].enabled") is False
    ann.ev("room.start(room.stream).then(() => 0)")
    assert ann.ev("room.stream.getTracks().map((track) => track.readyState)") == ["live", "live"]


@pytest.mark.parametrize("later", ["stop", "start"])
def test_the_last_of_start_and_stop_counts(site, chrome, later):
    """The browser asks the user, who decides otherwise in the meantime."""
    tab = site.enter(chrome, "ann")
    tab.ev("""(() => {
      const real = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      window.given = [];
      const asked = [];
      navigator.mediaDevices.getUserMedia = async (media) => {
        const stream = await real(media);
        given.push(stream);
        await new Promise((yes) => asked.push(yes));
        return stream;
      };
      window.allow = (number) => asked[number]();
      window.first = room.start().then(() => "on", (error) => error.name);
    })()""")
    tab.until("given.length === 1")
    if later == "stop":
        tab.ev("room.stop()")
    else:
        tab.ev("window.second = room.start().then(() => 'on'); 0")
        tab.until("given.length === 2")
        tab.ev("allow(1)")
        assert tab.ev("second") == "on"
    tab.ev("allow(0)")
    assert tab.ev("first") == "AbortError"
    assert tab.ev("given[0].getTracks().every((track) => track.readyState === 'ended')")
    assert tab.ev("room.stream === (given[1] ?? null)")


def test_a_failed_connection_starts_again_with_new_servers(site, chrome):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    ann.ev("""(() => {
      const { pc } = [...room.links.values()][0];
      const set = pc.setConfiguration.bind(pc), restart = pc.restartIce.bind(pc);
      window.did = [];
      pc.setConfiguration = (config) => { did.push("servers"); set(config); };
      pc.restartIce = () => { did.push("restart"); restart(); };
      Object.defineProperty(pc, "connectionState", { get: () => "failed", configurable: true });
      pc.onconnectionstatechange();
      delete pc.connectionState;
    })()""")
    ann.until("did.length === 2")
    assert ann.ev("did") == ["servers", "restart"]
    ann.until("[...room.links.values()][0].pc.signalingState === 'stable'")
    assert ann.ev("room.send(1)") == 1


def refusing(what: str, times: int) -> str:
    """The browser refuses the first descriptions of new connections, as Chrome does at times."""
    return f"""
      window.refused = [];
      const real = RTCPeerConnection.prototype.setLocalDescription, wait = setTimeout;
      window.setTimeout = (call, ms) => wait(call, ms === 15000 ? 1000 : ms);
      RTCPeerConnection.prototype.setLocalDescription = async function (...args) {{
        const what = this.remoteDescription ? "answer" : "offer";
        if (what !== "{what}" || this.localDescription || refused.length >= {times}) return real.apply(this, args);
        refused.push(this);
        throw new DOMException("not yet", "OperationError");
      }};"""


@pytest.mark.parametrize("what", ["offer", "answer"])
def test_a_refused_description_gets_another_connection(site, chrome, what):
    ann, bob = (site.enter(chrome, name, before=refusing(what, 2)) for name in ("ann", "bob"))
    connected(ann, bob)
    assert sorted(tab.ev("refused.length") for tab in (ann, bob)) == [0, 2]  # one offers, the other answers
    for tab in (ann, bob):
        assert tab.ev("seen.errors.length === refused.length")
        assert tab.ev("refused.every((pc) => pc.signalingState === 'closed')")
    ann.ev("room.start().then(() => 0)")
    bob.until(PLAYS)
    bob.ev("room.start().then(() => 0)")
    ann.until(PLAYS)


@pytest.mark.parametrize("what", ["offer", "answer"])
def test_after_three_refusals_both_pages_know(site, chrome, what):
    ann, bob = (site.enter(chrome, name, before=refusing(what, 99)) for name in ("ann", "bob"))
    for tab in (ann, bob):
        tab.until("seen.states.includes('failed')")
    assert sorted(tab.ev("refused.length") for tab in (ann, bob)) == [0, 3]
    assert sorted(tab.ev("seen.errors.length") for tab in (ann, bob)) == [0, 3]
    assert ann.ev("room.send(1)") == 0
    ann.ev("room.leave()")
    bob.until("!seen.peers.length && seen.states.at(-1) === 'left'", 5)


def test_what_is_too_large_for_one_does_not_stop_the_others(site, chrome):
    ann, bob, cy = (site.enter(chrome, name) for name in ("ann", "bob", "cy"))
    connected(ann, bob, cy)
    assert ann.ev("[...room.links.values()][0].data.send = () => { throw new Error('full'); }, room.send(1)") == 1
    assert ann.ev("seen.errors") == ["Error: full"]


@pytest.mark.parametrize("how", ["leave", "close the tab"])
def test_who_leaves_is_gone_at_once(site, chrome, how):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    bob.ev("room.leave()") if how == "leave" else bob.close()
    ann.until("!seen.peers.length && seen.states.at(-1) === 'left'", 5)  # far below peer_ttl_s
    assert ann.ev("room.send(1)") == 0


def test_the_call_goes_on_when_the_way_to_the_server_breaks(site, chrome):
    ann, bob = (site.enter(chrome, name, before=KEEP_SOCKETS) for name in ("ann", "bob"))
    connected(ann, bob)
    ann.ev("sockets[0].close()")
    ann.until("room.socket === null")
    assert ann.ev("room.send('still here')") == 1
    ann.ev("room.start().then(() => 0)")  # over HTTP now
    bob.until(PLAYS)
    assert "left" not in ann.ev("seen.states") + bob.ev("seen.states")


def test_who_was_away_too_long_is_connected_anew(site, chrome):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    rooms = site.rtc.rooms
    with rooms._rooms_lock:
        next(peer for peer in rooms._rooms["lobby"].values() if peer.name == "ann").entered += 1
    rooms.wake("lobby", list(rooms._rooms["lobby"]))
    for tab in (ann, bob):
        tab.until("seen.states.includes('left') && seen.states.filter((state) => state === 'open').length === 2")
    assert bob.ev("room.send(1)") == 1


def test_a_revoked_person_is_out(site, chrome):
    ann, bob = (site.enter(chrome, name) for name in ("ann", "bob"))
    connected(ann, bob)
    site.ch.revoke_subject("bob")
    bob.until("seen.ended.length")
    assert bob.ev("seen.ended") == ["ticket"]
    assert bob.ev("room.links.size") == 0
    ann.until("!seen.peers.length", 5)


def test_a_full_room_refuses_the_next(serve, chrome):
    site = Site(serve, max_peers=2)
    connected(*(site.enter(chrome, name) for name in ("ann", "bob")))
    tab = chrome.open(site.url)
    why = tab.ev(f"uxRtc.join({{ticket: {json.dumps(site.rtc.ticket('lobby'))}}}).then(() => 'in', (error) => error.why)")
    assert why == "full"


def test_a_page_that_gives_tickets_by_function_comes_back_with_a_new_one(site, chrome):
    asked = []

    @site.app.post("/ticket")
    def ticket() -> dict:
        asked.append(site.rtc.ticket("lobby", sub="ann", name="ann"))
        return {"ticket": asked[-1]}

    tab = chrome.open(site.url)
    tab.ev("""(async () => {
      window.seen = { ended: [] };
      const ticket = async () => (await (await fetch("/ticket", { method: "POST" })).json()).ticket;
      window.room = await uxRtc.join({ ticket, onEnd: (why) => seen.ended.push(why) });
    })()""")
    site.ch.revoke_ticket(asked[0])
    until(lambda: tab.ev("1") and len(asked) == 2, "a second ticket")
    tab.until(f"room.ticket === {json.dumps(asked[1])} && room.peers.length === 0 && !seen.ended.length")
    until(lambda: site.rtc.rooms._rooms.get("lobby"), "ann is back")


def test_the_page_may_use_no_camera_without_a_secure_address(site, chrome):
    tab = site.enter(chrome, "ann", before="Object.defineProperty(Navigator.prototype, 'mediaDevices', {value: undefined})")
    assert "https or localhost" in tab.ev("room.start().then(() => '', String)")

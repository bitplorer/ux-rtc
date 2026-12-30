"""The page's side of LiveKit, with a stand-in for livekit-client: no test loads the real one."""
from __future__ import annotations

import json

import pytest

from tests.test_call_chrome import Site

LIVEKIT = {"livekit_url": "wss://calls.example", "livekit_key": "key", "livekit_secret": "s" * 32}
FAKE = """
window.did = [];
window.fake = { Room: class {
  constructor(options) { this.options = options; }
  async connect(...where) { did.push("connect"); this.where = where; }
} };
"""
# Instead of the network, when the script is put into the page.
NO_NETWORK = FAKE + """
window.scripts = [];
const append = Element.prototype.append;
Element.prototype.append = function (node) {
  if (!(node instanceof HTMLScriptElement)) return append.apply(this, arguments);
  scripts.push([node.src, node.integrity, node.crossOrigin]);
  setTimeout(() => {
    if (window.offline) return node.onerror();
    window.LivekitClient = fake;
    node.onload();
  });
};
"""


@pytest.fixture
def site(serve):
    return Site(serve, **LIVEKIT)


def call(ticket: str, more: str = "") -> str:
    return f"uxRtc.livekit({{ ticket: {json.dumps(ticket)}, {more} }})"


def test_the_page_gets_a_connected_room(site, chrome):
    tab = chrome.open(site.url, NO_NETWORK)
    more = "options: { dynacast: true }, onRoom: (room, client) => did.push(client === fake && !room.where)"
    ticket = site.rtc.livekit_ticket("hall", sub="ann")
    tab.ev(f"(async () => {{ window.room = await {call(ticket, more)}; await {call(ticket)}; }})()")
    assert tab.ev("did") == [True, "connect", "connect"]
    assert tab.ev("room.options") == {"dynacast": True}
    url, token = tab.ev("room.where")
    assert url == "wss://calls.example" and token.count(".") == 2
    [[src, integrity, origin]] = tab.ev("scripts")  # once
    assert src.startswith("https://cdn.jsdelivr.net/npm/livekit-client@")
    assert integrity.startswith("sha256-") and origin == "anonymous"


def test_the_client_of_the_page_is_used(site, chrome):
    tab = chrome.open(site.url, NO_NETWORK + "window.LivekitClient = fake;")
    tab.ev(f"{call(site.rtc.livekit_ticket('hall'))}.then(() => 0)")
    assert tab.ev("scripts") == []


def test_the_page_hears_why_it_cannot_enter(site, chrome):
    tab = chrome.open(site.url, NO_NETWORK)
    assert tab.ev(f"{call(site.rtc.ticket('hall'))}.catch((error) => error.why)") == "ticket"
    assert tab.ev("did") == []


def test_a_script_that_did_not_load_is_tried_again(site, chrome):
    tab = chrome.open(site.url, NO_NETWORK + "window.offline = true;")
    ticket = site.rtc.livekit_ticket("hall")
    assert "not loaded" in tab.ev(f"{call(ticket)}.catch(String)")
    tab.ev("window.offline = false")
    tab.ev(f"{call(ticket)}.then(() => 0)")
    assert tab.ev("[scripts.length, did]") == [2, ["connect"]]

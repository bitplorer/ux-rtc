"""The rooms, in memory and in Redis: both keep the same promises."""
from __future__ import annotations

import threading

import pytest

from tests.conftest import until
from ux_rtc import redis_rooms, rooms
from ux_rtc.redis_rooms import RedisRooms
from ux_rtc.rooms import INBOX_MAX, MAX_SIGNAL_BYTES, MAX_TABS, MemoryRooms, NotInRoom, Replaced, RoomFull

OFFER = {"type": "offer", "sdp": "v=0\r\n"}


class Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now

    time = monotonic


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(rooms, "time", clock)
    monkeypatch.setattr(redis_rooms, "time", clock)
    return clock


@pytest.fixture
def shared(fake_redis):
    """Opens one more worker on the Redis of the test."""
    opened = []

    def worker(max_peers: int = 3) -> RedisRooms:
        opened.append(RedisRooms("redis://x", prefix="t", max_peers=max_peers, peer_ttl_s=30))
        return opened[-1]

    yield worker
    for one in opened:
        one.close()


@pytest.fixture(params=["memory", "redis"])
def store(request, clock):
    if request.param == "memory":
        return MemoryRooms(max_peers=3, peer_ttl_s=30)
    return request.getfixturevalue("shared")()


def enter(store, peer, room="r", conn="c", since=0, person=None, take=True):
    return store.enter(room, peer, person=person or peer, name=peer.upper(), conn=conn, since=since, take=take)


def names(store, peer, room="r"):
    return [one["id"] for one in enter(store, peer, room)[0]]


def test_who_is_in_a_room_sees_who_else_is(store):
    enter(store, "a")
    peers, signals = enter(store, "b")
    assert [(one["id"], one["name"]) for one in peers] == [("a", "A"), ("b", "B")] and signals == []
    assert names(store, "c", room="other") == ["c"]


def test_a_full_room_lets_in_nobody_new_but_keeps_who_is_there(store):
    for peer in "abc":
        enter(store, peer)
    with pytest.raises(RoomFull):
        enter(store, "d")
    assert names(store, "a") == ["a", "b", "c"]
    store.leave("r", "a", conn="c")
    assert names(store, "d") == ["b", "c", "d"]


def test_a_signal_waits_until_it_is_seen(store):
    enter(store, "a")
    enter(store, "b")
    store.signal("r", "a", "b", "offer", OFFER)
    store.signal("r", "a", "b", "ice", None)
    first = enter(store, "b")[1]
    assert [(one["from"], one["kind"], one["payload"]) for one in first] == [("a", "offer", OFFER), ("a", "ice", None)]
    assert enter(store, "b")[1] == first  # the answer was lost: it asks again
    assert enter(store, "b", since=first[0]["id"])[1] == first[1:]
    assert enter(store, "b", since=first[1]["id"])[1] == []
    assert enter(store, "b")[1] == []  # what was seen is gone
    assert enter(store, "a")[1] == []


def test_ids_rise_also_after_a_restart(store, clock):
    enter(store, "a")
    enter(store, "b")
    for _ in range(3):
        store.signal("r", "a", "b", "ice", None)
    ids = [one["id"] for one in enter(store, "b")[1]]
    assert ids == sorted(set(ids)) and ids[0] >= clock.now * 1000


def test_signals_are_only_for_who_is_in_the_room(store):
    enter(store, "a")
    enter(store, "b", room="other")
    for sender, to in (("a", "b"), ("b", "a"), ("a", "nobody")):
        with pytest.raises(NotInRoom):
            store.signal("r", sender, to, "offer", OFFER)


def test_who_is_silent_is_out_and_comes_back_as_new(store, clock):
    entered = enter(store, "a")[0][0]["entered"]
    enter(store, "b")
    store.signal("r", "b", "a", "offer", OFFER)
    clock.now += 20
    enter(store, "b")
    clock.now += 20
    assert names(store, "b") == ["b"]
    with pytest.raises(NotInRoom):
        store.signal("r", "a", "b", "offer", OFFER)
    peers, signals = enter(store, "a")
    assert peers[0]["entered"] > entered and signals == []


def test_only_the_last_connection_can_leave(store):
    enter(store, "a", conn="old")
    enter(store, "a", conn="new")
    enter(store, "b")
    store.leave("r", "a", conn="old")
    assert names(store, "b") == ["a", "b"]
    store.leave("r", "a", conn="new")
    store.leave("r", "a", conn="new")
    assert names(store, "b") == ["b"]


def test_an_old_connection_neither_holds_a_peer_nor_brings_it_back(store):
    enter(store, "b")
    enter(store, "a", conn="old")
    enter(store, "a", conn="old", take=False)
    woken = []
    store.listen("r", "a", lambda: woken.append(1))
    enter(store, "a", conn="new")
    assert woken  # the old one looks, and finds out
    with pytest.raises(Replaced):
        enter(store, "a", conn="old", take=False)
    enter(store, "a", conn="new", take=False)
    store.leave("r", "a", conn="new")
    for conn in ("old", "new"):
        with pytest.raises(Replaced):
            enter(store, "a", conn=conn, take=False)
    assert names(store, "b") == ["b"]


def test_one_person_cannot_take_all_places(clock, shared):
    for store in (MemoryRooms(max_peers=8, peer_ttl_s=30), shared(max_peers=8)):
        for number in range(MAX_TABS):
            enter(store, f"a{number}", person="ann")
        with pytest.raises(RoomFull, match="you are in"):
            enter(store, "a9", person="ann")
        enter(store, "a0", person="ann")  # who is in stays in
        enter(store, "b", person="bob")
        enter(store, "a9", person="ann", room="other")
        enter(store, "a0", person="ann with a new ticket")
        enter(store, "a9", person="ann")


def test_who_is_woken_when_the_room_is_still_full(clock):
    store, woken = MemoryRooms(max_peers=2, peer_ttl_s=30), []
    enter(store, "gone", room="other")
    store.listen("other", "stays", lambda: woken.append(1))
    clock.now += 20
    enter(store, "stays", room="other")
    enter(store, "a")
    enter(store, "b")
    woken.clear()
    clock.now += 15
    with pytest.raises(RoomFull):
        enter(store, "c")
    assert woken


def test_an_inbox_does_not_grow_without_end(store):
    enter(store, "a")
    enter(store, "b")
    for number in range(INBOX_MAX + 5):
        store.signal("r", "a", "b", "ice", {"candidate": str(number)})
    kept = enter(store, "b")[1]
    assert len(kept) == INBOX_MAX and kept[-1]["payload"] == {"candidate": str(INBOX_MAX + 4)}
    assert kept[0]["payload"] == {"candidate": "5"}


def test_nobody_pushes_the_signals_of_another_out(store):
    for peer in "abc":
        enter(store, peer)
    store.signal("r", "a", "b", "offer", OFFER)
    for _ in range(INBOX_MAX + 5):
        store.signal("r", "c", "b", "ice", None)
    assert enter(store, "b")[1][0]["payload"] == OFFER
    store.leave("r", "c", conn="c")
    store.signal("r", "a", "b", "ice", None)
    assert [one["from"] for one in enter(store, "b")[1]] == ["a", "a"]  # nothing of who has left


def test_news_wake_the_others_and_nothing_else_does(store):
    woken = []
    stops = [store.listen("r", peer, lambda peer=peer: woken.append(peer)) for peer in "ab"]
    enter(store, "a")
    enter(store, "b")
    assert woken[:1] == ["a"] and "b" not in woken
    woken.clear()
    enter(store, "a")
    enter(store, "b")
    store.leave("r", "a", conn="another")
    assert woken == []
    store.signal("r", "a", "b", "offer", OFFER)
    assert set(woken) == {"b"}
    store.leave("r", "b", conn="c")
    assert set(woken) == {"b", "a"}
    for stop in stops:
        stop()
        stop()
    woken.clear()
    enter(store, "b")
    assert woken == []


def test_an_empty_room_takes_no_memory(clock):
    store = MemoryRooms(max_peers=3, peer_ttl_s=30)
    for number in range(50):
        enter(store, "a", room=str(number))
    clock.now += 40
    enter(store, "a", room="last")
    assert list(store._rooms) == ["last"]


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("offer", None), ("offer", {"sdp": 1}), ("answer", {"sdp": "x"}), ("chat", {}), (None, None), ([], {}),
        ("ice", {}), ("ice", "x"), ("ice", {"candidate": "x", "sdpMid": 1}), ("ice", {"candidate": "x", "sdpMLineIndex": "0"}),
        ("offer", {"sdp": "v=" + "x" * MAX_SIGNAL_BYTES}),
    ],
)
def test_what_is_no_signal_is_refused(store, kind, payload):
    enter(store, "a")
    enter(store, "b")
    with pytest.raises(ValueError):
        store.signal("r", "a", "b", kind, payload)
    assert enter(store, "b")[1] == []


def test_the_other_side_gets_only_known_fields(store):
    enter(store, "a")
    enter(store, "b")
    store.signal("r", "a", "b", "answer", {"type": "offer", "sdp": "v=0", "more": 1})
    store.signal("r", "a", "b", "ice", {"candidate": "c", "sdpMid": "0", "sdpMLineIndex": 0, "more": 1})
    assert [one["payload"] for one in enter(store, "b")[1]] == [
        {"type": "answer", "sdp": "v=0"}, {"candidate": "c", "sdpMid": "0", "sdpMLineIndex": 0},
    ]


# --- more than one worker ----------------------------------------------------


def test_workers_share_rooms_and_wake_each_other(shared):
    one, two = shared(), shared()
    woken = threading.Event()
    enter(one, "a")
    one.listen("r", "a", woken.set)
    # Until the reader of the first worker listens, a wake is lost. That only delays.
    until(lambda: one._redis.pubsub_numsub("t:wake")[0][1], "the first worker listens")
    assert names(two, "b") == ["a", "b"]
    assert woken.wait(5)
    woken.clear()
    two.signal("r", "b", "a", "offer", OFFER)
    assert woken.wait(5)
    assert enter(one, "a")[1][0]["payload"] == OFFER


def test_two_workers_cannot_both_give_the_last_place(shared, monkeypatch):
    one, two = shared(max_peers=2), shared(max_peers=2)
    enter(one, "a")
    look = two._present

    def look_and_be_late(*args):
        monkeypatch.setattr(two, "_present", look)
        found = look(*args)
        enter(one, "b")
        return found

    monkeypatch.setattr(two, "_present", look_and_be_late)
    with pytest.raises(RoomFull):
        enter(two, "c")
    assert names(one, "a") == ["a", "b"]


def test_everything_in_redis_ends_by_itself(shared):
    store = shared()
    enter(store, "a")
    enter(store, "b")
    store.signal("r", "a", "b", "offer", OFFER)
    keys = store._redis.keys("*")
    assert len(keys) == 3 and all(0 < store._redis.ttl(key) <= 90 for key in keys)


def test_a_store_that_was_closed_listens_again(shared):
    store = shared()
    store.listen("r", "a", lambda: None)
    first = store._reader
    store.close()
    assert not first.is_alive()
    store.listen("r", "a", lambda: None)
    assert store._reader.is_alive()

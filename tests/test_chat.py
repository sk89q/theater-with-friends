from __future__ import annotations

import asyncio
import json

import pytest

from theater import chat
from theater.chat import ChatError, ChatRoom

CID = "client-0001"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def room(clock=None):
    return ChatRoom(clock=clock or Clock(), wall=lambda: 1700000000.0)


def say(r, text="hi", cid=CID, addr="10.0.0.1", name="Ann", **kw):
    return r.post(name, text, cid, addr, **kw)


def refused(call, status):
    with pytest.raises(ChatError) as info:
        call()
    assert info.value.status == status
    return info.value


# ------------------------------------------------------------------ cleaning


def test_clean_removes_controls_breaks_and_bidi():
    assert chat.clean("a\x00b‮c⁦d") == "abcd"
    assert chat.clean("a\nb\r\nc\td") == "a b c d"
    assert chat.clean("a b") == "a b"
    assert chat.clean("  a    b  ") == "a b"


def test_clean_does_not_normalise():
    assert chat.clean("é") == "é"  # not rewritten to the single character


def test_clean_keeps_real_stacks_and_cuts_absurd_ones():
    arabic = "ب" + "ّ" + "َ" + "ٰ" + "ۡ" + "ۢ"  # a fully vowelled letter, 5 marks
    assert chat.clean(arabic) == arabic
    assert chat.clean("a" + "́" * 100 + "b́") == "a" + "́" * chat.MAX_MARKS + "b́"


@pytest.mark.parametrize("text", ["", "   ", "​", "⁠", "﻿", "ㅤ", "⠀", "ᅟᅠ", "\x00\n"])
def test_invisible_only_is_refused(text):
    refused(lambda: say(room(), text), 400)
    refused(lambda: say(room(), "x", name=text), 400)


def test_zwj_is_kept_for_emoji():
    assert say(room(), "\U0001f468‍\U0001f469").text == "\U0001f468‍\U0001f469"


def test_length_edges():
    r = room()
    assert say(r, "x" * 300).text == "x" * 300
    refused(lambda: say(r, "x" * 301), 400)
    assert say(r, "x", name="n" * 20)
    refused(lambda: say(r, "x", name="n" * 21), 400)
    # length is measured after cleaning
    assert say(r, "  " + "x" * 300 + "\n")


def test_field_types_and_cid():
    r = room()
    refused(lambda: say(r, 5), 400)
    refused(lambda: say(r, "x", name=None), 400)
    for bad in (None, 5, "short", "has space!", CID + "\n", "x" * 41):
        refused(lambda bad=bad: say(r, "x", cid=bad), 400)


def test_address_keys():
    assert chat.address_key("::ffff:1.2.3.4") == "1.2.3.4"
    assert chat.address_key("2001:db8::1") == chat.address_key("2001:db8::ffff")
    assert chat.address_key("2001:db8:0:1::1") != chat.address_key("2001:db8::1")
    assert chat.address_key("unknown") == "unknown"
    assert chat.address_key("1.2.3.4:5555") == "1.2.3.4:5555"
    assert len(chat.address_key("x" * 500)) == 64
    assert chat.address_key(None) == "None"


def test_parse_event_id():
    assert chat.parse_event_id("ab12cd34-17") == ("ab12cd34", 17)
    for bad in (
        None,
        "",
        "x",
        "-5",
        "ab-",
        "ab-x",
        "ab-1.5",
        "ab--1",
        "a" * 70 + "-1",
        5,
        "ab-" + "9" * 20,
    ):
        assert chat.parse_event_id(bad) is None


# --------------------------------------------------------------- ids, ring


def test_event_ids_and_public_fields():
    r = room()
    a, b = say(r), say(r)
    assert a.id == f"{r.epoch}-1" and b.id == f"{r.epoch}-2"
    assert "-" not in r.epoch
    assert set(a.as_event()) == {"id", "time", "name", "text", "who"}
    assert a.as_event()["time"] == 1700000000.0
    assert a.who == chat.who_of(CID) and len(a.who) == 10
    r.clear()
    assert say(r).id == f"{r.epoch}-4"  # the clear took 3


def test_history_is_bounded():
    r = room()
    for i in range(chat.RING + 5):
        say(r, f"m{i}", rate=False)
    assert len(r.ring) == chat.RING
    assert r.ring[0].text == "m5"


# ------------------------------------------------------------------ streams


def drain(sub):
    out = []
    while not sub.queue.empty():
        out.append(sub.queue.get_nowait())
    return out


def history_texts(sub):
    return [m.text for m in sub.history]


def test_resume_cases():
    r = room()
    for i in range(5):
        say(r, f"m{i}", rate=False)
    ids = [m.id for m in r.ring]

    s = r.subscribe("a", CID, ids[2])  # same epoch, still in the ring
    assert not s.reset and history_texts(s) == ["m3", "m4"]
    s = r.subscribe("a", CID, ids[4])  # nothing missed
    assert not s.reset and s.history == []
    s = r.subscribe("a", CID, "deadbeef-3")  # other epoch (restart)
    assert s.reset and len(s.history) == 5
    s = r.subscribe("a", CID, f"{r.epoch}-99")  # from the future
    assert s.reset
    s = r.subscribe("a", CID, "garbage" * 20)  # unparseable: reset and everything
    assert s.reset and len(s.history) == 5
    s = r.subscribe("a", CID, None)  # first connect
    assert not s.reset and len(s.history) == 5

    r.clear()
    say(r, "after", rate=False)
    s = r.subscribe("a", CID, ids[4])  # missed the clear
    assert s.reset and history_texts(s) == ["after"]
    clear_id = f"{r.epoch}-{r.last_clear_n}"
    s = r.subscribe("a", CID, clear_id)  # saw the clear
    assert not s.reset and history_texts(s) == ["after"]


def test_resume_older_than_the_ring():
    r = room()
    for i in range(chat.RING + 10):
        say(r, f"m{i}", rate=False)
    assert r.subscribe("a", CID, f"{r.epoch}-5").reset
    assert not r.subscribe("a", CID, f"{r.epoch}-{10}").reset  # exactly at the edge
    s = r.subscribe("a", CID, f"{r.epoch}-{r.n - 1}")
    assert history_texts(s) == [f"m{chat.RING + 9}"]


def test_stream_order_and_no_gap_or_repeat():
    async def go():
        r = room()
        say(r, "old")
        sub = r.subscribe("a", CID)
        gen = r.stream(sub)
        first = await gen.__anext__()
        assert first.startswith("event: hello") and chat.who_of(CID) in first
        history = await gen.__anext__()  # advance past the history chunk, then post
        assert history.index('"old"') < history.index("event: live")
        say(r, "new")
        nxt = await asyncio.wait_for(gen.__anext__(), 1)
        assert '"new"' in nxt and "event: message" in nxt and f"id: {r.epoch}-2" in nxt
        await gen.aclose()
        r.unsubscribe(sub)
        assert r.subs == []

    asyncio.run(go())


def test_stream_never_carries_address_or_cid():
    async def go():
        r = room()
        say(r, "secret?", addr="203.0.113.9")
        sub = r.subscribe("a", CID)
        gen = r.stream(sub)
        text = await gen.__anext__() + await gen.__anext__()
        say(r, "again", addr="203.0.113.9")
        text += await gen.__anext__()
        assert "203.0.113.9" not in text and CID not in text and "addr" not in text
        await gen.aclose()

    asyncio.run(go())


def test_end_during_the_history_write_ends_the_stream():
    async def go():
        r = room()
        say(r, "old")
        sub = r.subscribe("a", CID)
        gen = r.stream(sub)
        await gen.__anext__()
        await gen.__anext__()
        r._end(sub)  # eviction while the history was being written
        rest = [chunk async for chunk in gen]
        assert len(rest) == 1 and rest[0].startswith("retry: ")
        assert 2000 <= int(rest[0].split()[1]) <= 6000

    asyncio.run(go())


def test_keepalive_and_disconnect():
    async def go():
        r = room()
        sub = r.subscribe("a", CID)
        gen = r.stream(sub, keepalive=0.01)
        await gen.__anext__()
        await gen.__anext__()
        assert await gen.__anext__() == ": keepalive\n\n"

        async def gone():
            return True

        gen2 = r.stream(r.subscribe("a", CID), keepalive=0.01, disconnected=gone)
        await gen2.__anext__()
        await gen2.__anext__()
        assert [c async for c in gen2] == []

    asyncio.run(go())


def test_close_wakes_subscribers_even_with_full_queues():
    async def go():
        r = room()
        subs = [r.subscribe("a", CID) for _ in range(3)]
        for _ in range(chat.QUEUE_SIZE - 1):
            say(r, "x", rate=False)
        assert subs[0].queue.qsize() == chat.QUEUE_SIZE - 1
        r.close()
        for sub in subs:
            chunks = [c async for c in r.stream(sub)]
            assert chunks[-1].startswith("retry: ")
        late = r.subscribe("b", CID)  # after close() a new stream ends at once
        assert [c async for c in r.stream(late)][-1].startswith("retry: ")
        assert late not in r.subs

    asyncio.run(go())


def test_slow_subscriber_is_dropped():
    async def go():
        r = room()
        slow, fast = r.subscribe("a", CID), r.subscribe("b", CID)
        for _ in range(chat.QUEUE_SIZE + 1):
            say(r, "x", rate=False)
            drain(fast)
        assert slow.ending and not fast.ending
        assert slow.queue.qsize() == 1  # only the sentinel: it was emptied first
        assert slow.queue.get_nowait() is chat._END

    asyncio.run(go())


def test_end_with_a_full_queue_and_twice():
    async def go():
        sub = chat.Subscriber("a", None)
        for i in range(chat.QUEUE_SIZE):
            sub.queue.put_nowait(i)
        r = room()
        r._end(sub)
        r._end(sub)
        assert sub.queue.qsize() == 1

    asyncio.run(go())


# ----------------------------------------------------------- stream limits


def test_stream_cap_evicts_newest_of_heaviest_address(monkeypatch):
    monkeypatch.setattr(chat, "MAX_LIVE", 5)
    monkeypatch.setattr(chat, "MAX_STREAMS", 8)

    async def go():
        r = room()
        a = [r.subscribe("1.1.1.1", CID) for _ in range(3)]
        b = [r.subscribe("2.2.2.2", CID) for _ in range(2)]
        # a new address (0 streams) while 'a' has 3: evicts a's newest
        r.subscribe("3.3.3.3", CID)
        assert a[2].ending and not a[0].ending and not a[1].ending
        # the heaviest address (now 2 live = tie with b) is refused: ties do not evict
        refused(lambda: r.subscribe("1.1.1.1", CID), 503)
        refused(lambda: r.subscribe("2.2.2.2", CID), 503)
        # a lighter address evicts the heaviest, never an ending stream
        r.subscribe("4.4.4.4", CID)
        assert sum(s.ending for s in a + b) == 2
        # ceiling counts ending ones too
        for _ in range(8 - len(r.subs)):
            r.subs.append(chat.Subscriber("9.9.9.9", None, ending=True))
        err = refused(lambda: r.subscribe("5.5.5.5", CID), 503)
        assert err.retry_after == 5

    asyncio.run(go())


def test_stream_open_rate_per_address(monkeypatch):
    clock = Clock()
    r = room(clock)
    monkeypatch.setattr(chat, "OPENS_PER_ADDR", 3)

    async def go():
        for _ in range(3):
            r.unsubscribe(r.subscribe("1.1.1.1", CID))
        err = refused(lambda: r.subscribe("1.1.1.1", CID), 429)
        assert err.retry_after and err.retry_after <= 10
        r.subscribe("2.2.2.2", CID)  # other address unaffected
        clock.now += chat.WINDOW + 1
        r.subscribe("1.1.1.1", CID)

    asyncio.run(go())


def test_stream_counts_come_from_the_set():
    async def go():
        r = room()
        sub = r.subscribe("a", CID)
        assert r.stream_count() == 1
        r.unsubscribe(sub)
        r.unsubscribe(sub)  # twice is harmless
        assert r.stream_count() == 0

    asyncio.run(go())


# -------------------------------------------------------------- rate limits


def test_per_client_limit_and_window_moves_with_the_clock():
    clock = Clock()
    r = room(clock)
    for _ in range(chat.MSG_PER_CID):
        say(r)
    err = refused(lambda: say(r), 429)
    assert err.retry_after >= 1
    say(r, cid="other-client")  # another client id is fine
    clock.now += chat.WINDOW + 1
    say(r)


def test_per_address_and_room_limits(monkeypatch):
    monkeypatch.setattr(chat, "MSG_PER_ADDR", 3)
    monkeypatch.setattr(chat, "MSG_PER_ROOM", 5)
    r = room()
    for i in range(3):
        say(r, cid=f"client-{i:04d}", addr="1.1.1.1")
    refused(lambda: say(r, cid="client-9999", addr="1.1.1.1"), 429)
    for i in range(2):
        say(r, cid=f"client-a{i:03d}", addr="2.2.2.2")
    refused(lambda: say(r, cid="client-b000", addr="3.3.3.3"), 429)


def test_attempts_count_even_when_invalid(monkeypatch):
    monkeypatch.setattr(chat, "ATTEMPTS_PER_CID", 4)
    r = room()
    for _ in range(4):
        refused(lambda: say(r, ""), 400)
    refused(lambda: say(r, "fine"), 429)


def test_address_attempts_limit(monkeypatch):
    monkeypatch.setattr(chat, "ATTEMPTS_PER_ADDR", 2)
    r = room()
    for i in range(2):
        refused(lambda i=i: say(r, "", cid=f"client-{i:04d}"), 400)
    refused(lambda: say(r, "x", cid="client-0009"), 429)


def test_mute_blocks_one_address_and_expires():
    clock = Clock()
    r = room(clock)
    r.mute("1.1.1.1")
    err = refused(lambda: say(r, addr="1.1.1.1"), 403)
    assert "muted for 10 more minutes" in err.message
    say(r, addr="2.2.2.2")
    clock.now += chat.MUTE_SECONDS + 1
    say(r, addr="1.1.1.1")


def test_mute_survives_a_flood_of_rate_entries(monkeypatch):
    monkeypatch.setattr(chat, "TABLE_MAX", 5)
    r = room()
    r.mute("1.1.1.1")
    for i in range(20):
        r.post("n", "x", f"client-{i:04d}", f"9.9.9.{i}")
    assert len(r._cid_msgs.data) <= 5
    refused(lambda: say(r, addr="1.1.1.1"), 403)


def test_windows_are_pruned_on_use():
    clock = Clock()
    r = room(clock)
    say(r)
    clock.now += chat.WINDOW + 1
    assert r._cid_msgs.count(CID) == 0 and CID not in r._cid_msgs.data


def test_sharing_and_warning(caplog):
    r = room()
    for i in range(chat.SHARED_WARN + 1):
        say(r, cid=f"client-{i:04d}", addr="1.1.1.1", rate=False)
    assert r.sharing("1.1.1.1") == chat.SHARED_WARN + 1
    assert sum("THEATER_TRUST_PROXY" in rec.message for rec in caplog.records) == 1
    say(r, cid="client-0099", addr="1.1.1.1", rate=False)
    assert sum("THEATER_TRUST_PROXY" in rec.message for rec in caplog.records) == 1


def test_sse_format():
    text = chat.sse("message", "ab-1", {"a": "é"})
    assert text.startswith("id: ab-1\nevent: message\ndata: {")
    assert text.endswith("\n\n")
    assert json.loads(text.split("data: ")[1])["a"] == "é"

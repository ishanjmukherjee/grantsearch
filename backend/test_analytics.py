"""Checks of what the analytics page counts (see analytics).

Usage: uv run --with pytest pytest test_analytics.py

The check of what is read needs a Postgres, as test_feedback's do, and is
skipped without TEST_DATABASE_URL.
"""

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

import analytics

T = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)  # noon in Chicago


def at(seconds: float) -> datetime:
    return T + timedelta(seconds=seconds)


def search(visit, when, q, seq, shown=None, total=5, cause="type", device="desktop", internal=False):
    return {"at": at(when), "visit": visit, "kind": "search", "internal": internal, "data": {"q": q, "seq": seq, "shown": shown, "total": total, "cause": cause, "ms": 100 + seq, "device": device}}


def did(visit, when, kind, device="desktop", **data):
    return {"at": at(when), "visit": visit, "kind": kind, "internal": False, "data": {"device": device} | data}


def named(id):
    return {"title": f"Project {id}", "number": 7} if id else None


def count(events, responses=(), since=None, internal=False):
    return analytics.summarize(sorted(events, key=lambda e: e["at"]), list(responses), since, at(3600), internal, named)


def typed(visit, start, word, first_seq=1, **more):
    """The searches of someone typing word a letter every 0.2 seconds."""
    return [search(visit, start + 0.2 * i, word[: i + 1], first_seq + i, shown=first_seq + i - 1 if i else None, **more) for i in range(len(word))]


def test_typing_is_one_search():
    [s] = analytics.settled(typed("v1", 0, "coral"))
    assert (s["q"], s["total"], s["clicks"]) == ("coral", 5, [])


def test_a_pause_settles_a_search_and_fast_retyping_does_not():
    events = typed("v1", 0, "cor") + [search("v1", 10, "cora", 4, shown=3), search("v1", 10.2, "coral", 5, shown=4), search("v1", 10.5, "corals", 6, shown=5)]
    assert [s["q"] for s in analytics.settled(events)] == ["cor", "corals"]


def test_a_search_never_on_screen_is_not_one():
    # "reef" was replaced before its results arrived: nothing names its seq as shown.
    events = [search("v1", 0, "coral", 1), search("v1", 5, "reef", 2, shown=1), search("v1", 5.1, "reefs", 3, shown=1)]
    assert [s["q"] for s in analytics.settled(events)] == ["coral", "reefs"]


def test_a_click_settles_a_search_however_soon_the_next():
    events = [search("v1", 0, "coral", 1), did("v1", 0.5, "click", project="p", on="search", seq=1, rank=3, link="page"), search("v1", 1, "reef", 2, shown=1)]
    first, second = analytics.settled(events)
    assert (first["q"], first["clicks"]) == ("coral", [3]) and second["q"] == "reef"


def test_filters_and_pages_are_the_same_search_and_browsing_is_none():
    events = [
        search("v1", 0, "", 1, cause="load", total=7000),
        search("v1", 5, "Coral  Reefs", 2, shown=1),
        search("v1", 20, "coral reefs", 3, shown=2, cause="filter", total=0),
        search("v1", 40, "", 4, shown=3),
    ]
    [s] = analytics.settled(events)
    assert (s["q"], s["key"], s["total"]) == ("coral reefs", "coral reefs", 0)


def test_the_numbers():
    events = (
        typed("v1", 0, "coral")
        + [did("v1", 10, "click", project="a", on="search", seq=5, rank=1, link="page"), did("v1", 12, "click", project="a", on="search", seq=5, rank=1, link="surg")]
        + typed("v2", 100, "coral", device="mobile")
        + [search("v2", 130, "zzz", 6, shown=5, total=0, device="mobile"), did("v2", 140, "expand", device="mobile", project="b", on="search", seq=6, rank=2)]
        + [search("v3", 200, "", 1, cause="load")]  # opened a page and did nothing: read never returns such a visit alone
        + typed("bot", 300, "coral", device="bot")
        + typed("own", 400, "coral", internal=True)
    )
    got = count(events)
    assert (got["visits"], got["searches"]) == (3, 3)
    assert got["clicked"] == pytest.approx(1 / 3) and got["nothing"] == pytest.approx(1 / 3)
    assert got["devices"] == {"desktop": 2, "mobile": 1}
    assert [(q["q"], q["visits"], q["searches"], q["clicked"]) for q in got["queries"]] == [("coral", 2, 2, 1), ("zzz", 1, 1, 0)]
    assert [(q["q"], q["visits"]) for q in got["found_nothing"]] == [("zzz", 1)]
    assert got["opened"] == [{"number": 7, "title": "Project a", "visits": 1}]
    assert [r["clicks"] for r in got["ranks"]] == [2, 0, 0, 0]
    assert got["left"] == [{"source": "surg", "clicks": 1}]
    assert got["ms"] == 103
    assert sum(o["visits"] for o in got["over"]) == 3 and got["over"][-1]["at"] == "2026-11-30T00:00:00"
    assert [len(v["story"]) for v in got["recent"]] == [3, 3]  # newest first; v3 searched for nothing
    assert count(events, internal=True)["visits"] == 4
    assert json.dumps(got)


def test_a_search_nobody_clicked_on_needs_enough_visits():
    events = [e for i in range(analytics.UNCLICKED) for e in typed(f"v{i}", 100 * i, "reef")]
    assert [q["q"] for q in count(events)["unclicked"]] == ["reef"]
    assert count(events[:-4])["unclicked"] == []
    assert count(events + [did("v0", 50, "click", project="a", on="search", seq=4, rank=1, link="page")])["unclicked"] == []


def test_the_period_keeps_the_visits_that_reached_it():
    events = typed("old", -86400 * 3, "reef") + typed("new", 0, "coral")
    got = count(events, since=at(3600) - timedelta(days=1))
    assert got["visits"] == 1 and got["hourly"] and len(got["over"]) == 25
    week = count(events, since=at(3600) - timedelta(days=7))
    assert week["visits"] == 2 and not week["hourly"] and len(week["over"]) == 8


def test_what_became_of_the_question():
    events = (
        [search("a", 0, "coral", 1, cause="load"), did("a", 20, "ask", seq=1, cause="wait")]
        + [search("b", 0, "coral", 1, cause="load"), did("b", 20, "ask", seq=1, cause="back"), did("b", 25, "dismiss", seq=1, cause="back")]
        + [search("c", 0, "coral", 1, cause="load"), did("c", 20, "ask", seq=1, cause="back")]
    )
    responses = [
        {"id": 1, "visit": "a", "created": at(30), "found": "partly"},
        {"id": 2, "visit": "c", "created": at(5), "found": "yes"},  # before the question: the form's button, not an answer to it
    ]
    ask = count(events, responses)["ask"]
    assert {k: ask[k] for k in ("shown", "answered", "closed", "alone")} == {"shown": 3, "answered": 1, "closed": 1, "alone": 1}
    assert ask["causes"]["wait"]["answered"] == 1 and ask["causes"]["back"] == {"shown": 2, "answered": 0, "closed": 1, "alone": 1}
    assert ask["found"] == {"partly": 1}
    told = count(events, responses)["recent"]
    assert any(t["kind"] == "answer" and t["response"] == 1 for v in told for t in v["story"])


def test_only_the_visits_that_did_something_are_read():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    import psycopg

    import querylog

    def clear():
        with psycopg.connect(url) as conn:
            conn.execute("DROP TABLE IF EXISTS events")
            conn.execute("DROP TABLE IF EXISTS feedback")

    clear()
    analytics.made = False
    try:
        with psycopg.connect(url) as conn:
            conn.execute(querylog.SCHEMA)
            rows = [search("crawler", 0, "", 1, cause="load")] + typed("person", 10, "coral") + [search("person", 5, "", 0, cause="load")] + [search(None, 20, "coral", 1)]
            for e in rows:
                conn.execute("INSERT INTO events (at, visit, kind, internal, data) VALUES (%s, %s, %s, %s, %s)", (e["at"], e["visit"], e["kind"], e["internal"], json.dumps(e["data"] | {"results": ["x"]})))
        events, responses = analytics.read(url, None)
        assert {e["visit"] for e in events} == {"person"} and len(events) == 6 and responses == []
        assert events[0]["data"]["cause"] == "load" and "results" not in events[0]["data"]
        assert analytics.read(url, at(3600)) == ([], [])
        assert analytics.summarize(events, responses, None, at(3600), False, named)["searches"] == 1
    finally:
        clear()
        analytics.made = False


def test_nothing_is_read_without_a_database():
    assert analytics.read(None, None) is None
    assert analytics.read("postgresql://nobody@127.0.0.1:1/none", None) is None


def test_a_bots_search_is_not_logged():
    import querylog

    log = querylog.QueryLog.__new__(querylog.QueryLog)
    log.thread, log.sha, log.queue = object(), None, querylog.queue.Queue(10)
    person = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15"
    for agent in (None, "", "Mozilla/5.0 (compatible; Googlebot/2.1)", "Mozilla/5.0 HeadlessChrome/130.0", "python-httpx/0.27"):
        log.put("abcdefgh12345678", "search", False, agent, {"q": "coral"})
    assert log.queue.empty()
    log.put("abcdefgh12345678", "search", False, person, {"q": "coral"})
    log.put("abcdefgh12345678", "project", False, "Mozilla/5.0 (compatible; Googlebot/2.1)", {"number": 1})
    assert [(row[2], json.loads(row[4])["device"]) for row in (log.queue.get_nowait(), log.queue.get_nowait())] == [("search", "desktop"), ("project", "bot")]

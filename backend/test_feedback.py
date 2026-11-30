"""Checks of the feedback form's backend (see feedback).

Usage: uv run --with pytest pytest test_feedback.py

The checks of what is stored need a Postgres to write to, and are skipped
without one. They make and drop the feedback table, so give them a database
of their own, never the site's:
docker run --rm -d -e POSTGRES_PASSWORD=test -p 54329:5432 postgres:17
TEST_DATABASE_URL=postgresql://postgres:test@localhost:54329/postgres uv run --with pytest pytest test_feedback.py
"""

import json
import os

import pytest

import feedback
import querylog

ID = "3f1c9a52-0b7e-4c1d-9a3e-5d2f8b6c7e10"


def part(**sent) -> bytes:
    return json.dumps({"response": ID} | sent).encode()


def test_a_tapped_answer_is_a_part():
    parsed = feedback.parse(part(found="no", visit="abcdefgh12345678", internal=True, path="/", search="?q=coral", seq=3))
    assert parsed == {
        "response": ID,
        "visit": "abcdefgh12345678",
        "internal": True,
        "context": {"path": "/", "search": "?q=coral", "seq": 3},
        "fields": {"found": "no"},
    }


def test_only_named_fields_are_set():
    assert feedback.parse(part(text="hello"))["fields"] == {"text": "hello"}
    assert feedback.parse(part(found=None, role=None))["fields"] == {"found": None, "role": None}


def test_text_is_trimmed_cut_and_emptied():
    assert feedback.parse(part(text="  hi\x00 there \n"))["fields"] == {"text": "hi there"}
    assert len(feedback.parse(part(text="é" * (feedback.MAX_TEXT + 1000)))["fields"]["text"]) == feedback.MAX_TEXT
    assert feedback.parse(part(text="   ", email=""))["fields"] == {"text": None, "email": None}


def test_an_email_is_kept_as_typed():
    assert feedback.parse(part(email=" someone@example.edu "))["fields"] == {"email": "someone@example.edu"}
    assert feedback.parse(part(email="call me instead"))["fields"] == {"email": "call me instead"}


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        json.dumps({"found": "no"}).encode(),  # no response id
        json.dumps({"response": "short", "found": "no"}).encode(),
        json.dumps({"response": "has spaces in it", "found": "no"}).encode(),
        json.dumps({"response": 12345678, "found": "no"}).encode(),
        part(),  # no answer
        part(visit="abcdefgh12345678"),  # no answer
        part(found="maybe"),
        part(found=True),
        part(role="professor"),
        part(text=["a list"]),
        part(email=5),
        part(found="no", text={"nested": 1}),  # one bad field refuses the part
    ],
)
def test_what_is_not_a_part_is_refused(body):
    assert feedback.parse(body) is None


def test_what_is_not_asked_for_is_dropped():
    parsed = feedback.parse(part(found="yes", visit="x", internal="yes", path=7, search=None, seq="many", admin=True, id=1))
    assert parsed["visit"] is None and parsed["internal"] is False
    assert parsed["context"] == {"path": None, "search": None, "seq": None}
    assert set(parsed) == {"response", "visit", "internal", "context", "fields"}


def test_a_filled_trap_is_spam():
    assert feedback.parse(part(found="yes", **{feedback.TRAP: "buy now"})) is feedback.SPAM
    assert feedback.parse(part(found="yes", **{feedback.TRAP: ""})) is not feedback.SPAM


def test_the_parts_of_a_minute_are_bounded(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(feedback.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(feedback, "MAX_PARTS", 3)
    store = feedback.Feedback(url=None)
    assert [store.allow(10) for _ in range(4)] == [True, True, True, False]
    clock[0] += 60
    assert [store.allow(10) for _ in range(4)] == [True, True, True, False]


def test_the_bytes_of_a_day_are_bounded(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(feedback.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(feedback, "MAX_BYTES", 250)
    store = feedback.Feedback(url=None)
    assert [store.allow(100), store.allow(100), store.allow(100)] == [True, True, False]
    assert store.allow(50)  # a part refused is not counted, so a smaller one still fits
    clock[0] += 3600  # the same day
    assert not store.allow(1)
    clock[0] += 86_400
    assert store.allow(100)


def test_the_largest_text_fits_in_a_part():
    # As a browser sends it: UTF-8, in which a character the text box counts
    # as one runs to three bytes.
    sent = {"response": ID, "found": "no", "text": "字" * feedback.MAX_TEXT, "email": "x" * feedback.MAX_EMAIL, "path": "/", "search": "?q=" + "x" * feedback.MAX_SEARCH}
    body = json.dumps(sent, ensure_ascii=False).encode()
    assert len(body) <= feedback.MAX_BODY
    assert len(feedback.parse(body)["fields"]["text"]) == feedback.MAX_TEXT


def test_nothing_is_stored_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert feedback.Feedback().write(feedback.parse(part(found="no")), None) is False


def test_an_unreachable_database_stores_nothing():
    store = feedback.Feedback(url="postgresql://nobody@127.0.0.1:1/none")
    assert store.write(feedback.parse(part(found="no")), None) is False


@pytest.fixture
def store():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    import psycopg

    with psycopg.connect(url) as conn:
        conn.execute("DROP TABLE IF EXISTS feedback")
    yield feedback.Feedback(url=url)
    with psycopg.connect(url) as conn:
        conn.execute("DROP TABLE IF EXISTS feedback")


def rows(store) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(store.url, row_factory=dict_row) as conn:
        return conn.execute("SELECT * FROM feedback ORDER BY id").fetchall()


def test_parts_of_a_response_make_one_row(store):
    agent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148"
    assert store.write(feedback.parse(part(found="no", visit="abcdefgh12345678", path="/", search="?q=coral", seq=2)), agent)
    assert store.write(feedback.parse(part(role="undergraduate", path="/p/1", search="")), agent)
    assert store.write(feedback.parse(part(found="partly", role="undergraduate", text="It's Zoë's “thesis”; DROP TABLE feedback;--", email="z@example.edu")), agent)
    [row] = rows(store)
    assert (row["found"], row["role"], row["email"]) == ("partly", "undergraduate", "z@example.edu")
    assert row["text"] == "It's Zoë's “thesis”; DROP TABLE feedback;--"
    assert row["visit"] == "abcdefgh12345678" and row["internal"] is False
    # The first part's context stands.
    assert row["context"] == {"path": "/", "search": "?q=coral", "seq": 2, "device": "mobile", "sha": None}
    assert row["updated"] > row["created"]


def test_a_part_leaves_the_fields_it_does_not_name(store):
    store.write(feedback.parse(part(found="yes", text="first")), None)
    store.write(feedback.parse(part(role="alum")), None)
    [row] = rows(store)
    assert (row["found"], row["role"], row["text"]) == ("yes", "alum", "first")


def test_an_answer_taken_back_is_cleared(store):
    store.write(feedback.parse(part(found="yes", role="alum")), None)
    store.write(feedback.parse(part(found=None)), None)
    [row] = rows(store)
    assert (row["found"], row["role"]) == (None, "alum")


def test_responses_are_separate_rows(store):
    store.write(feedback.parse(part(found="yes")), None)
    other = json.dumps({"response": "another-response-id", "found": "no"}).encode()
    store.write(feedback.parse(other), None)
    assert [r["found"] for r in rows(store)] == ["yes", "no"]


def test_export_and_delete(store, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", store.url)
    store.write(feedback.parse(part(found="yes", text="keep")), None)
    store.write(feedback.parse(json.dumps({"response": "another-response-id", "text": "drop"}).encode()), None)
    feedback.export(None)
    exported = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["text"] for r in exported] == ["keep", "drop"]
    feedback.delete([exported[1]["id"], 999])
    assert capsys.readouterr().out == f"Deleted 1 of 2: {exported[1]['id']}.\n"
    assert [r["text"] for r in rows(store)] == ["keep"]


def event(**sent) -> bytes:
    return json.dumps(sent).encode()


def test_what_became_of_the_question_is_an_event():
    sent = event(kind="ask", visit="abcdefgh12345678", internal=True, seq=4, cause="back", project="surg-2021-167", text="no")
    assert querylog.report(sent, set()) == ("abcdefgh12345678", "ask", True, {"seq": 4, "cause": "back"})
    assert querylog.report(event(kind="dismiss", seq="x", cause="bored"), set()) == (None, "dismiss", False, {"seq": None, "cause": None})


def test_a_result_event_still_needs_a_known_project():
    click = dict(kind="click", project="surg-2021-167", on="search", seq=1, rank=2, link="page")
    assert querylog.report(event(**click), {"surg-2021-167"})[1] == "click"
    assert querylog.report(event(**click), set()) is None
    assert querylog.report(event(kind="answer", seq=1), set()) is None


def test_the_latest_responses_are_newest_first(store, monkeypatch):
    store.write(feedback.parse(part(found="yes", text="first")), None)
    store.write(feedback.parse(json.dumps({"response": "another-response-id", "text": "second"}).encode()), None)
    store.write(feedback.parse(json.dumps({"response": "a-third-response-id", "text": "third"}).encode()), None)
    assert [r["text"] for r in store.latest()] == ["third", "second", "first"]
    assert json.dumps(store.latest())  # as JSON can hold them
    monkeypatch.setattr(feedback, "LATEST", 2)
    assert [r["text"] for r in store.latest()] == ["third", "second"]


def test_there_are_no_responses_before_the_table_exists(store):
    assert store.latest() == []


def test_responses_cannot_be_read_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert feedback.Feedback().latest() is None


class Asked:
    """A request with these headers, as much of one as app.refusal reads."""

    def __init__(self, **headers):
        self.headers = headers


def basic(user: str, password: str) -> str:
    import base64

    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_the_responses_page_wants_the_key(monkeypatch):
    import app

    monkeypatch.delenv("FEEDBACK_KEY", raising=False)
    assert app.refusal(Asked(authorization=basic("me", ""))).status_code == 404
    monkeypatch.setenv("FEEDBACK_KEY", "a long pass: phrase é")
    assert app.refusal(Asked()).status_code == 401
    for wrong in (basic("me", "guess"), basic("me", ""), "Basic not-base64!", "Basic", "Bearer a long pass: phrase é", basic("a long pass", "phrase é")):
        refused = app.refusal(Asked(authorization=wrong))
        assert refused.status_code == 401 and "Basic" in refused.headers["www-authenticate"]
    assert app.refusal(Asked(authorization=basic("me", "a long pass: phrase é"))) is None
    assert app.refusal(Asked(authorization=basic("", "a long pass: phrase é"))) is None

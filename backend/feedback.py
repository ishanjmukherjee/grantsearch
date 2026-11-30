"""Feedback: what visitors tell the site through its feedback form.

Responses go to one Postgres table, feedback, in the database the query log
uses (DATABASE_URL); without it (development, scripts) none can be stored,
and the form says it could not send. Each row is one response:

- response: the random id the browser gives a response when it starts one
  (see Feedback in frontend/src/App.tsx). The form sends a response in parts,
  each tapped answer as it is given, what is typed at each pause in the
  typing, and then everything on Send, and every part names this id, so the
  parts make one row. A row is therefore also what a visitor gave and then
  left without pressing Send.
- created, updated: when the first part and the latest arrived
- visit, internal: as in the query log (see querylog), so a response can be
  read beside its tab's searches, and the site's own testing left out
- found: whether the visitor found what they were looking for (FOUND)
- role: which of ROLES they say describes them
- text: what they wrote
- email: the address they gave for a reply
- context: where they were, as JSON: path and search (the page's path and
  query string), seq (the number of the search whose results were on screen,
  as in the query log), device and sha (as in the query log)

Every answer is optional, so any of found, role, text and email may be null.
A part sets only the fields it names; one it names as null is cleared, as
when a visitor takes a tapped answer back. Context is the first part's.

No IP address, cookie or User-Agent is stored. A response may hold an email
address and whatever its writer chose to say, so the table is private, as the
query log is: it stays in the database, never in this repository.

Unlike the query log, a response is written before its request is answered,
so the form can say truthfully whether it was sent.

The endpoint is open to anyone, so a part is checked field by field (parse),
and MAX_PARTS and MAX_BYTES bound what is stored. The form has a field no visitor sees
(TRAP); a part that fills it is from a script that fills every field, and is
dropped while being told it was stored.

The site shows the responses at /feedback (feedback.html, served by app) to
whoever gives the password in FEEDBACK_KEY; Feedback.latest is what it reads.

Usage: python -m feedback export [--days N]
       python -m feedback delete ID [ID ...]
export prints the responses as JSON lines, oldest first; delete removes the
rows with those ids, as export prints them. The database is reachable only
inside the Railway project, so run them in the deployed service:
railway ssh --service web python -m feedback export
"""

import argparse
import json
import os
import re
import threading
import time
from datetime import UTC, datetime

import querylog

FOUND = ("yes", "partly", "no", "browsing")
ROLES = ("undergraduate", "graduate", "faculty_staff", "alum", "other")
FIELDS = ("found", "role", "text", "email")  # what a part may set
TRAP = "topic"
MAX_BODY = 100_000  # bytes of a part: MAX_TEXT characters can run to four bytes each
MAX_TEXT = 20_000  # characters, as the form's text box allows
MAX_EMAIL = 1000  # more than an address needs: the field takes whatever is typed
MAX_PATH = 200
MAX_SEARCH = 4000  # a query of the 2,000 characters the search accepts, encoded, and its filters
# What is stored over all visitors: at most MAX_PARTS parts a minute, and
# MAX_BYTES bytes of them a day.
#
# MAX_PARTS is sized for 150 people a minute finishing a response of the
# usual length, as when a class is asked for feedback at once. Such a
# response is about 13 parts: 2 tapped answers, about 8 of typing (the form
# sends what is typed at each pause of 0.6 seconds, and 40 words at 40 words
# a minute has about one such pause every 5 words), 2 of an email address,
# and Send. 150 x 13 is 1,950; the half again above that is for slower
# typists, who pause between more keys and so send more parts.
#
# The parts are a few hundred bytes each, so MAX_BYTES is far above what
# visitors send; it bounds what a flood of the largest parts can write to
# the database's disk.
MAX_PARTS = 3000
MAX_BYTES = 100_000_000
MINUTE, DAY = 60, 86_400
LATEST = 500  # the responses the site's page of them shows, the newest

SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    response text NOT NULL UNIQUE,
    created timestamptz NOT NULL,
    updated timestamptz NOT NULL,
    visit text,
    internal boolean NOT NULL,
    found text,
    role text,
    text text,
    email text,
    context jsonb NOT NULL
);
"""

RESPONSE = re.compile(r"[A-Za-z0-9_-]{8,40}")

SPAM = object()  # what parse returns for a part that fills the trap


def clean(value: str, limit: int) -> str | None:
    """A string a visitor typed, without the NULs Postgres refuses and cut to
    limit characters; None if nothing is left."""
    return value.replace("\x00", "").strip()[:limit] or None


def parse(body: bytes) -> dict | object | None:
    """A part of a response as the browser sent it: its response id, visit,
    internal, context, and fields, the answers it sets; SPAM for one that
    fills the trap; or None when it is not one. Only what is described above
    is kept, each value checked: a field of the wrong type refuses the whole
    part, since the form never sends one."""
    try:
        sent = json.loads(body)
    except ValueError:
        return None
    if not isinstance(sent, dict):
        return None
    response = sent.get("response")
    if not isinstance(response, str) or not RESPONSE.fullmatch(response):
        return None
    if sent.get(TRAP):
        return SPAM
    fields = {}
    for name, allowed in (("found", FOUND), ("role", ROLES)):
        if name in sent:
            if sent[name] is not None and sent[name] not in allowed:
                return None
            fields[name] = sent[name]
    for name, limit in (("text", MAX_TEXT), ("email", MAX_EMAIL)):
        if name in sent:
            if sent[name] is not None and not isinstance(sent[name], str):
                return None
            fields[name] = None if sent[name] is None else clean(sent[name], limit)
    if not fields:
        return None
    visit = sent.get("visit")
    path, search = sent.get("path"), sent.get("search")
    return {
        "response": response,
        "visit": querylog.visit(visit if isinstance(visit, str) else None),
        "internal": sent.get("internal") is True,
        "context": {
            "path": clean(path, MAX_PATH) if isinstance(path, str) else None,
            "search": clean(search, MAX_SEARCH) if isinstance(search, str) else None,
            "seq": querylog.number(sent.get("seq")),
        },
        "fields": fields,
    }


class Feedback:
    def __init__(self, url: str | None = None) -> None:
        self.url = url or os.environ.get("DATABASE_URL")
        self.sha = os.environ.get("RAILWAY_GIT_COMMIT_SHA")
        self.lock = threading.Lock()
        self.made = False  # whether the table is known to exist
        self.parts = (0, 0)  # the minute being counted, and the parts stored in it
        self.bytes = (0, 0)  # the day being counted, and the bytes of the parts stored in it

    def allow(self, size: int) -> bool:
        """Whether one more part, of size bytes as sent, fits in this
        minute's MAX_PARTS and this day's MAX_BYTES, counting it if so."""
        now = time.monotonic()
        minute, day = int(now // MINUTE), int(now // DAY)
        with self.lock:
            parts = self.parts[1] + 1 if self.parts[0] == minute else 1
            stored = self.bytes[1] + size if self.bytes[0] == day else size
            if parts > MAX_PARTS or stored > MAX_BYTES:
                return False
            self.parts, self.bytes = (minute, parts), (day, stored)
            return True

    def write(self, part: dict, user_agent: str | None) -> bool:
        """Store a part as parse returns it: start its response's row, or set
        its fields on the row the response has. False when it could not be
        stored: there is no database, or it cannot be reached."""
        if not self.url:
            return False
        import psycopg

        fields = part["fields"]
        # The column names are those of FIELDS that the part names, never a visitor's text.
        columns = [name for name in FIELDS if name in fields]
        now = datetime.now(UTC)
        context = part["context"] | {"device": querylog.device(user_agent), "sha": self.sha}
        insert = f"""
            INSERT INTO feedback (response, created, updated, visit, internal, context, {", ".join(columns)})
            VALUES (%s, %s, %s, %s, %s, %s, {", ".join(["%s"] * len(columns))})
            ON CONFLICT (response) DO UPDATE SET updated = EXCLUDED.updated,
                {", ".join(f"{name} = EXCLUDED.{name}" for name in columns)}
        """
        values = [part["response"], now, now, part["visit"], part["internal"], json.dumps(context), *(fields[name] for name in columns)]
        try:
            with psycopg.connect(self.url, connect_timeout=5) as conn:
                if not self.made:
                    conn.execute(SCHEMA)
                conn.execute(insert, values)
            self.made = True
            return True
        except (psycopg.Error, OSError) as e:
            # Never the part itself: it holds what a visitor wrote.
            print(f"feedback: {type(e).__name__}, a part was not stored", flush=True)
            return False


    def latest(self) -> list[dict] | None:
        """The LATEST newest responses, newest first, each as export prints
        one; None when they could not be read."""
        if not self.url:
            return None
        import psycopg

        try:
            with psycopg.connect(self.url, connect_timeout=5) as conn:
                if not self.made:
                    conn.execute(SCHEMA)
                rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM feedback ORDER BY created DESC, id DESC LIMIT %s", (LATEST,)).fetchall()
            self.made = True
        except (psycopg.Error, OSError) as e:
            print(f"feedback: {type(e).__name__}, the responses were not read", flush=True)
            return None
        return [record(row) for row in rows]


COLUMNS = ("id", "response", "created", "updated", "visit", "internal", "found", "role", "text", "email", "context")


def record(row: tuple) -> dict:
    """A row of COLUMNS as JSON can hold it."""
    r = dict(zip(COLUMNS, row))
    r["created"], r["updated"] = r["created"].isoformat(), r["updated"].isoformat()
    return r


def connect():
    import psycopg

    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL to the feedback's database.")
    return psycopg.connect(url)


def export(days: int | None) -> None:
    where = "WHERE created >= now() - make_interval(days => %s)" if days is not None else ""
    with connect() as conn:
        rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM feedback {where} ORDER BY created, id", (days,) if days is not None else None)
        for row in rows:
            print(json.dumps(record(row), ensure_ascii=False))


def delete(ids: list[int]) -> None:
    with connect() as conn:
        gone = conn.execute("DELETE FROM feedback WHERE id = ANY(%s) RETURNING id", (ids,)).fetchall()
    print(f"Deleted {len(gone)} of {len(ids)}: {', '.join(str(i) for (i,) in sorted(gone)) or 'none'}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    exporting = commands.add_parser("export", help="print the responses as JSON lines, oldest first")
    exporting.add_argument("--days", type=int, help="only the last N days")
    deleting = commands.add_parser("delete", help="remove the rows with these ids")
    deleting.add_argument("ids", type=int, nargs="+", metavar="ID")
    args = parser.parse_args()
    if args.command == "export":
        export(args.days)
    else:
        delete(args.ids)


if __name__ == "__main__":
    main()

"""Feedback: what visitors tell the site through its feedback form.

Responses go to one Postgres table, feedback, in the database the query log
uses (DATABASE_URL); without it (development, scripts) none can be stored,
and the form says it could not send. Each row is one response:

- response: the random id the browser gives a response when it starts one
  (see Feedback in frontend/src/App.tsx). The form sends a response in parts,
  each tapped answer as it is given and then everything on Send, and every
  part names this id, so the parts make one row.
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
and LIMITS bounds how many are stored. The form has a field no visitor sees
(TRAP); a part that fills it is from a script that fills every field, and is
dropped while being told it was stored.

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
MAX_BODY = 20_000  # bytes of a part: MAX_TEXT characters can run to four bytes each
MAX_TEXT = 4000  # characters, as the form's text box allows
MAX_EMAIL = 254
MAX_PATH = 200
MAX_SEARCH = 4000  # a query of the 2,000 characters the search accepts, encoded, and its filters
# Parts stored in each window of seconds, over all visitors. A response is a
# handful of parts, so these are far above what visitors send and bound what
# a flood can write.
LIMITS = ((60, 60), (86_400, 3000))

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
        self.counts = [(0, 0)] * len(LIMITS)  # for each of LIMITS, the window being counted and the parts stored in it

    def allow(self) -> bool:
        """Whether one more part fits in every one of LIMITS, counting it if so."""
        now = time.monotonic()
        with self.lock:
            counts = []
            for (seconds, most), (window, n) in zip(LIMITS, self.counts):
                current = int(now // seconds)
                counts.append((current, n + 1 if window == current else 1))
                if counts[-1][1] > most:
                    return False
            self.counts = counts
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


def connect():
    import psycopg

    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL to the feedback's database.")
    return psycopg.connect(url)


COLUMNS = ("id", "response", "created", "updated", "visit", "internal", "found", "role", "text", "email", "context")


def export(days: int | None) -> None:
    where = "WHERE created >= now() - make_interval(days => %s)" if days is not None else ""
    with connect() as conn:
        rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM feedback {where} ORDER BY created, id", (days,) if days is not None else None)
        for row in rows:
            r = dict(zip(COLUMNS, row))
            r["created"], r["updated"] = r["created"].isoformat(), r["updated"].isoformat()
            print(json.dumps(r, ensure_ascii=False))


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

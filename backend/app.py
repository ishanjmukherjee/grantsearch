"""HTTP API for project search.

- GET /api/search?q=...&source=surg|expo|theses|nurj|leopold&from=YEAR&to=YEAR&discipline=ID&area=AREA&n=20&offset=0
  returns {"results": [...], "total": int, "disciplines": [...], "empty":
  [...], "filed": [...]}, each result
  as search.public describes it, with "named": the names printed on it that
  the query names a person by (search.Index.named), for the site to mark; "total" counts the matches at every offset.
  An empty or missing q browses all projects, most recent first. source may
  be given more than once and keeps the projects any of them has a record of;
  discipline, likewise, keeps the projects filed under any of them;
  area, also more than once, is a choice a project meets by being filed
  under any discipline of the area (pipeline.disciplines.AREAS), and a
  discipline of an area that is given is not a choice of its own; with two
  choices or more the projects that meet them all come first, and "filed"
  is {"of", "all", "any"}, how many choices there are and how many projects
  are in each part (see search.parts), and otherwise null;
  "disciplines" is the ids of those to offer as filters, the likeliest first,
  and "empty" is the ids of those none of the matches are filed under;
  neither changes with the ones chosen (see search).
- GET /api/project/NUMBER returns {"project": ..., "similar": [...]} for the
  project a share number leads to (see pipeline.share_ids), or 404.
- GET /api/names returns {"names": [[name, alone, whole], ...]}, the names
  the search box completes, likeliest first, each with how many letters of
  its first word must be typed before that word alone is completed (null for
  never), and whether that word typed whole starts a completion (see
  people.People.completions). It changes only with the index, so browsers
  may keep it for a day.
- GET /api/health returns {"ok": true} once the index is loaded.
- POST /api/event takes a browser's report of what a visitor did with a
  result, or of what became of the feedback question (see querylog.report),
  and always answers 204.
- POST /api/feedback takes a part of a response to the feedback form (see
  feedback) and answers 204 once it is stored, 400 if it is not one, 429
  when too many are arriving, or 503 if it could not be stored.
- GET /feedback serves a page of the responses to the feedback form
  (feedback.html), and GET /feedback/responses the responses it shows, as
  {"responses": [...], "limit": int}: the newest, newest first (see
  feedback.Feedback.latest). Both want HTTP Basic authentication whose
  password is the FEEDBACK_KEY environment variable, under any username, and
  answer 404 where it is not set, so nothing is served without one.
- GET /analytics serves a page of how the site is used (analytics.html), and
  GET /analytics/summary?range=day|week|month|all&internal=1 the numbers it
  shows (see analytics.summarize), under the same password. internal=1
  counts the site's own testing too.
- GET /p/NUMBER serves the frontend's page with the project's title and a
  description in its head, for link previews.
- GET / serves the frontend's page with the number of projects in the index
  in its head, which the page's opening sentence gives.
- Everything else serves the built frontend from frontend/dist, when it
  exists; in development the Vite dev server serves it instead.

Searches, project page loads and those reports go to the query log (see
querylog), with the X-Visit, X-Seq, X-Shown, X-Cause and X-Internal headers
the frontend sends.

Requests for www.prowl.nu and the service's Railway address are redirected
permanently to the same path and query on prowl.nu, the site's one canonical
host.

Usage: uv run uvicorn app:app [--reload]
"""

import base64
import gzip
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles

import analytics
import feedback
import querylog
import search
from pipeline.disciplines import AREAS, IDS

FRONTEND_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"
FEEDBACK_PAGE = Path(__file__).with_name("feedback.html")
ANALYTICS_PAGE = Path(__file__).with_name("analytics.html")
SITE = "Prowl"
DESCRIPTION_CHARS = 200
CANONICAL_HOST = "prowl.nu"
REDIRECTED_HOSTS = {"www.prowl.nu", "web-production-b5a13.up.railway.app"}
CAUSES = ("load", "type", "name", "complete", "filter", "page", "back")
NAMES_MAX_AGE = 24 * 60 * 60
MAX_REPORT = 2000  # bytes of a browser's report; they run to about 200


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.index = index = search.Index()
    app.state.known = {r["id"] for p in index.projects for r in p["records"]} | {e["id"] for p in index.projects for e in p["entries"]}
    # A project by the id of any of its records and listings, as events name it.
    app.state.owner = {id: p for p in index.projects for id in [r["id"] for r in p["records"]] + [e["id"] for e in p["entries"]]}
    # The names the search box completes, the same for every request, so
    # written and compressed once.
    names = json.dumps({"names": index.people.completions}, separators=(",", ":")).encode()
    app.state.names = (names, gzip.compress(names))
    app.state.log = querylog.QueryLog()
    app.state.feedback = feedback.Feedback()
    yield
    app.state.log.close()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def canonical_host(request: Request, call_next):
    if request.headers.get("host", "").split(":")[0].lower() in REDIRECTED_HOSTS:
        return RedirectResponse(str(request.url.replace(scheme="https", netloc=CANONICAL_HOST)), status_code=301)
    return await call_next(request)


def log(request: Request, kind: str, data: dict) -> None:
    """Add what a request did to the query log, with the visit its headers name."""
    headers = request.headers
    app.state.log.put(querylog.visit(headers.get("x-visit")), kind, headers.get("x-internal") == "1", headers.get("user-agent"), data)


@app.get("/api/search")
def search_projects(
    request: Request,
    q: str = Query("", max_length=2000),
    source: Annotated[list[Literal["surg", "expo", "theses", "nurj", "leopold"]] | None, Query()] = None,
    year_from: int | None = Query(None, alias="from"),
    year_to: int | None = Query(None, alias="to"),
    discipline: Annotated[list[Literal[tuple(IDS)]] | None, Query()] = None,
    area: Annotated[list[Literal[tuple(AREAS)]] | None, Query()] = None,
    n: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> dict:
    years = None if year_from is None and year_to is None else (year_from or 0, year_to or 9999)
    start = time.perf_counter()
    areas = tuple(dict.fromkeys(area or ()))
    covered = {d for a in areas for d in AREAS[a]}
    choices = (*((d,) for d in dict.fromkeys(discipline or ()) if d not in covered), *(tuple(AREAS[a]) for a in areas))
    chosen = tuple(d for choice in choices for d in choice)
    sources = tuple(dict.fromkeys(source or ()))
    results, total, offered, empty, filed = app.state.index.search(q, sources, years, n, offset, choices)
    cause = request.headers.get("x-cause")
    log(request, "search", {
        "q": q.replace("\x00", ""),  # Postgres refuses JSON holding a NUL
        "source": list(sources),
        "from": year_from,
        "to": year_to,
        "discipline": list(chosen),
        "n": n,
        "offset": offset,
        "total": total,
        "results": [p["id"] for p in results],
        "ms": round((time.perf_counter() - start) * 1000),
        "seq": querylog.number(request.headers.get("x-seq")),
        "shown": querylog.number(request.headers.get("x-shown")),
        "cause": cause if cause in CAUSES else None,
    })
    named = app.state.index.named(q) if q.strip() else {}
    return {"results": [search.public(p) | {"named": named.get(p["id"], [])} for p in results], "total": total, "disciplines": offered, "empty": empty, "filed": filed}


@app.get("/api/names")
def names(request: Request) -> Response:
    plain, packed = app.state.names
    headers = {"Cache-Control": f"public, max-age={NAMES_MAX_AGE}", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(packed, media_type="application/json", headers=headers | {"Content-Encoding": "gzip"})
    return Response(plain, media_type="application/json", headers=headers)


@app.get("/api/project/{number}")
def project(request: Request, number: int) -> dict:
    p = app.state.index.project(number)
    similar = app.state.index.similar(p) if p else []
    log(request, "project", {"number": number, "project": p and p["id"], "similar": [x["id"] for x in similar]})
    if p is None:
        raise HTTPException(404, "No project has this number.")
    return {"project": search.public(p), "similar": [search.public(x) for x in similar]}


@app.post("/api/event", status_code=204)
async def event(request: Request) -> Response:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REPORT:
            return Response(status_code=204)
    if (found := querylog.report(body, app.state.known)) and app.state.log.allow_report():
        visit, kind, internal, data = found
        app.state.log.put(visit, kind, internal, request.headers.get("user-agent"), data)
    return Response(status_code=204)


@app.post("/api/feedback", status_code=204)
async def give_feedback(request: Request) -> Response:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > feedback.MAX_BODY:
            return Response(status_code=400)
    part = feedback.parse(body)
    if part is None:
        return Response(status_code=400)
    store = app.state.feedback
    if not store.allow(len(body)):
        return Response(status_code=429)
    # A script that filled the trap is told what a visitor would be.
    if part is feedback.SPAM:
        return Response(status_code=204)
    stored = await run_in_threadpool(store.write, part, request.headers.get("user-agent"))
    return Response(status_code=204 if stored else 503)


def description(r: dict) -> str:
    """A link preview's description: the start of the first abstract (a
    poster's, else a thesis's or paper's), or who won a title-only grant or
    wrote a title-only thesis. A faculty project's is whose it is and which
    Leopold Fellows assisted, not what the faculty member wrote in offering
    it, which reads as a call for an assistant."""
    listings = sorted((e for x in r["records"] for e in x.get("listings", [])), key=lambda e: e["id"])
    abstracts = [e["abstract"] for e in listings] + [x["abstract"] for x in r["records"] if x.get("abstract") and x["kind"] != "fellowship"]
    if abstracts:
        text = " ".join(abstracts[0].split())
        return text if len(text) <= DESCRIPTION_CHARS else text[:DESCRIPTION_CHARS].rsplit(" ", 1)[0] + "…"

    def names(people: list[str]) -> str:
        return " and ".join(people) if len(people) <= 2 else f"{', '.join(people[:-1])}, and {people[-1]}"

    if grant := next((x for x in r["records"] if x["kind"] == "grant"), None):
        return f"{'AY URG' if grant['source'] == 'ay_urg' else 'SURG'} {grant['year']} grant awarded to {names(grant['students'])}."
    if fellowships := [x for x in r["records"] if x["kind"] == "fellowship"]:
        fellows = list(dict.fromkeys(name for x in fellowships for name in x["students"]))
        first, last = fellowships[0]["academic_year"], fellowships[-1]["academic_year"]
        when = first if first == last else f"{first} to {last}"
        who = f"Leopold Fellow{'s' if len(fellows) > 1 else ''} {names(fellows)}" if len(fellows) <= 3 else f"{len(fellows)} Leopold Fellows"
        return f"{names(fellowships[-1]['advisors'])}'s research, assisted by {who}, {when}."
    x = next(x for x in r["records"] if x["kind"] in ("thesis", "paper"))
    what = f"{x['department']} honors thesis" if x["kind"] == "thesis" else "NURJ paper"
    return f"{what} by {names(x['students'])}, {x['year']}."


PRIVATE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}


def refusal(request: Request) -> Response | None:
    """The answer to a request that may not read the feedback, or None for
    one that may: one giving FEEDBACK_KEY as its Basic password."""
    key = os.environ.get("FEEDBACK_KEY")
    if not key:
        return Response(status_code=404)
    scheme, _, given = request.headers.get("authorization", "").partition(" ")
    password = None
    if scheme.lower() == "basic":
        try:
            password = base64.b64decode(given, validate=True).decode().partition(":")[2]
        except ValueError:
            pass
    if password is None or not secrets.compare_digest(password.encode(), key.encode()):
        return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Prowl feedback", charset="UTF-8"'})
    return None


@app.get("/feedback")
def feedback_page(request: Request) -> Response:
    return refusal(request) or HTMLResponse(FEEDBACK_PAGE.read_text(), headers=PRIVATE)


@app.get("/feedback/responses")
def feedback_responses(request: Request) -> Response:
    if refused := refusal(request):
        return refused
    responses = app.state.feedback.latest()
    if responses is None:
        return Response(status_code=503, headers=PRIVATE)
    return JSONResponse({"responses": responses, "limit": feedback.LATEST}, headers=PRIVATE)


def named(id) -> dict | None:
    """The title and share number of the project an event names, as the
    frontend shows a project whose sources print no title."""
    p = app.state.owner.get(id)
    if p is None:
        return None
    title = p["title"] or (f"Untitled Project: {p['made_title']}" if p["made_title"] else "Untitled Project")
    return {"title": title, "number": p["share"]}


@app.get("/analytics")
def analytics_page(request: Request) -> Response:
    return refusal(request) or HTMLResponse(ANALYTICS_PAGE.read_text(), headers=PRIVATE)


@app.get("/analytics/summary")
def analytics_summary(request: Request, span: Annotated[Literal["day", "week", "month", "all"], Query(alias="range")] = "week", internal: bool = False) -> Response:
    if refused := refusal(request):
        return refused
    counted = analytics.summary(span, internal, named)
    if counted is None:
        return Response(status_code=503, headers=PRIVATE)
    return JSONResponse(counted, headers=PRIVATE)


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


if FRONTEND_DIR.exists():
    page = (FRONTEND_DIR / "index.html").read_text()

    @app.get("/p/{number}", response_class=HTMLResponse)
    def project_page(number: str) -> HTMLResponse:
        p = app.state.index.project(int(number)) if number.isdigit() else None
        if p is None:
            return HTMLResponse(page, status_code=404)
        r = search.public(p)
        # As the frontend shows a project whose sources print no title.
        name = r["title"] or (f"Untitled Project: {r['made_title']}" if r["made_title"] else "Untitled Project")
        title, desc = escape(f"{name} — {SITE}"), escape(description(r))
        head = (
            f'<meta name="description" content="{desc}" />'
            f'<meta property="og:title" content="{escape(name)}" />'
            f'<meta property="og:description" content="{desc}" />'
            f'<meta property="og:site_name" content="{SITE}" />'
            f'<meta property="og:type" content="article" />'
            '<meta name="twitter:card" content="summary" />'
        )
        return HTMLResponse(page.replace(f"<title>{SITE}</title>", f"<title>{title}</title>{head}"))

    @app.get("/", response_class=HTMLResponse)
    def search_page() -> HTMLResponse:
        held = f'<meta name="projects" content="{len(app.state.index.projects)}" />'
        return HTMLResponse(page.replace("<title>", f"{held}<title>", 1))

    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True))

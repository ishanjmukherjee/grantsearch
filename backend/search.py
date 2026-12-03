"""Hybrid search over projects: BM25 and dense retrieval fused with RRF.

- BM25 covers every project: title, people, advisors, abstracts (and what a
  fellowship's faculty wrote of their project), and the
  card's fields, concepts, acronyms and generated queries (not the gloss).
- Dense: the query is embedded on the CPU with QUERY_MODEL, which shares the
  index's embedding space, and a project scores
  max(W_DOC * best of its document and summary sims, W_QUERY * best
  generated-query sim). Projects whose title-only card is a refusal have no
  vectors and are found by BM25 alone.

The query model cannot read many acronyms, lowercase ones especially: it
splits "qpcr" into "q", "pc" and "r" and matches quantum physics. So before
embedding, each word of the query that is an acronym search expands gets its
expansion appended ("qpcr (qPCR, quantitative polymerase chain reaction)");
BM25 sees the query as typed. Which acronyms those are is judged once for the
whole site, apart from the cards that propose them (see pipeline.acronyms): a
wrong expansion pulls the dense side toward another field ("sec filings"
toward the Super Elongation Complex) with nothing to tell the searcher why,
while a missing one costs little, since BM25 still matches the acronym as
typed and the searcher can type the expansion.

An empty query browses every project matching the filters in a fixed order.
SURG (2007-2024) and the posters (2003-2026) cover different years, so a
single newest-first list would open on two years of posters alone. Instead,
grants (by latest grant year) and projects without a grant (by latest Expo
or Symposium year, or for a thesis or paper alone its year) are each sorted newest first, shuffled within a year by a hash of the id, and
merged in proportion to their sizes so both run out together. Filtered to one
source, browsing is newest first by that source's year; filtered to several,
by the latest year any of them gives the project. Leopold fellowships
(2008-2026), faculty projects with no grant, run among the posters by their
latest year.

A query that names someone puts that person's projects first, ahead of the
fused ranking, when people.People.pins is confident it is a name: most people
search their own name first, and the dense side cannot read names, so fusion
alone often ranks another student who shares a first name above them. Pinned
projects are ordered by how well the name matched, then, if the query has
other words ("han liu robotics"), by the fused ranking, or else most recent
first.

Quoted phrases ("spectral geometry", or between curly quotes as phones type
them) keep only the projects that show each phrase: in the title, a name, an
advisor line, an Expo title, an abstract or a fellowship's description, as public() gives them, ignoring
case and runs of whitespace, and not inside a longer word at either end. The
rest is ranked as usual on the query with its quote marks dropped; a matching
project the ranking leaves out, as when the phrase is all stopwords, follows in
browse order. An unclosed quote is ignored, so a phrase being typed does not
empty the results before it is closed. The frontend finds and highlights the
phrases the same way.

Disciplines (see pipeline.disciplines) narrow the results to the projects
filed under any of those chosen, as several sources keep the projects any of
them has a record of. Unlike the source and year filters they are
applied to the finished ranking, so choosing one drops results without
reordering those left. Choosing several puts first the projects filed under
all of them, then the rest, each part in the ranking's order, and the search
says how many projects each part holds (see parts): someone who chooses Music
and Mathematics may want work that is both, and most pairs of disciplines
share few projects or none, so the rest follow rather than leaving the page
empty. A query's ranking is otherwise left alone: how many of the chosen
disciplines a project is filed under says less than how well it matches.
With no query there is no such ranking, and the rest are ordered by how many
of those chosen they are filed under, the most first, and then as browsing
orders them. What is chosen is a list of choices, each a discipline or a
whole area; a project meets an area by being filed under any of its
disciplines. A search also says which disciplines to offer: those of
its first FACET_N results before any discipline is chosen, the commonest
first and, of two as common, the one met first. Choosing a discipline thus
leaves the others on offer. With no query the disciplines are counted over every
project the other filters keep, each project under its main discipline alone:
the order is then of how much work is done in each, and Area & global studies,
a second or third discipline of 545 projects and the main one of 23, does not
stand ahead of History.

A search also says which disciplines are empty: those none of its results
are filed under, again before any discipline is chosen, so that choosing one
alone would leave nothing. It gives no counts beyond that. A query ranks
every project that has vectors, so the number of its results in a discipline
is how much of the index the discipline holds within the other filters, and
says little about the query.

A project's similar projects are those whose document or summary vectors are
nearest any of its own; one without vectors uses a search for its title, or
without one its first abstract, and has none if it has neither.

Results carry only real data (titles, people, years, abstracts, source links),
as the project's records (see public); cards only aid ranking. The one thing
a result carries that no source prints is the disciplines the project is
filed under, which the frontend sets apart from the source tags. Index rows are
keyed by the record whose card they come from (see pipeline.projects.rows).

Usage: uv run python -m search QUERY [--source surg|expo|theses|nurj|leopold ...] [--years FROM TO] [--discipline ID ...] [-n 10]
"""

import argparse
import hashlib
import itertools
import json
import re

import bm25s
import numpy as np
import Stemmer
from sentence_transformers import SentenceTransformer

from people import People
from pipeline import acronyms, disciplines, share_ids
from pipeline.projects import (
    DIM,
    INDEX_DIR,
    QUERY_MODEL,
    QUERY_MODEL_REVISION,
    load_projects,
    rows,
)
from pipeline.records import same_person
from pipeline.scrape_surg import DATA_DIR, fold

W_DOC = 1.0
W_QUERY = 0.6  # query-query cosines run well above query-doc ones
RRF_K = 60
# Low term-frequency saturation: containing a query word counts for more than
# repeating it, which the cards' generated queries and concepts do a lot.
BM25_K1 = 0.5
FACET_N = 50  # the results a query's disciplines are counted over
QUOTE_MARKS = "\"\u201c\u201d"
QUOTED = re.compile(f"[{QUOTE_MARKS}]([^{QUOTE_MARKS}]*)[{QUOTE_MARKS}]")

stemmer = Stemmer.Stemmer("english")


# The record sources each source filter keeps: Expo includes its predecessor,
# the Undergraduate Research Symposium.
TAGS = {"surg": "SURG", "ay_urg": "AY URG", "expo": "Expo", "symposium": "Symposium", "theses": "Thesis", "nurj": "NURJ", "leopold": "Leopold"}
FILTERS = {"surg": ("surg",), "expo": ("expo", "symposium"), "theses": ("theses",), "nurj": ("nurj",), "leopold": ("leopold",)}


def tokenize(texts: list[str]) -> list[list[str]]:
    return bm25s.tokenize([fold(t) for t in texts], stopwords="en", stemmer=stemmer, return_ids=False, show_progress=False)


def names(people: list[dict]) -> list[str]:
    return [f"{p['first']} {p['last']}" for p in people]


def advisor_name(a: dict) -> str:
    """An advisor as shown: their name, then any affiliation in parentheses."""
    name = f"{a['first']} {a['last']}".strip()
    return f"{name} ({a['affiliation']})" if a.get("affiliation") else name


def advisor_line(people: list[dict]) -> str:
    return ", ".join(advisor_name(a) for a in people)


def grants(p: dict) -> list[dict]:
    return [r for r in p["records"] if r["kind"] == "grant"]


def students(r: dict) -> list[dict]:
    return [x for x in r["people"] if x["role"] == "student"]


def mentors(r: dict) -> list[dict]:
    return [x for x in r["people"] if x["role"] == "advisor"]


def fellowships(p: dict) -> list[dict]:
    return [r for r in p["records"] if r["kind"] == "fellowship"]


def bm25_text(p: dict) -> str:
    parts = [p["title"]]
    for g in grants(p):
        parts += names(students(g))
    for e in p["entries"]:
        parts += names(e["presenters"])
    for r in p["records"]:
        if r["kind"] in ("thesis", "paper"):
            parts += [r["title"], *names(students(r)), advisor_line([a for a in r["people"] if a["role"] == "advisor"]), r["abstract"]]
    # A poster's listings repeat its title, advisor and abstract; count each once.
    parts += dict.fromkeys(x for e in p["entries"] for x in (e["title"], advisor_line(e["advisors"]), e["abstract"]))
    # So do a project's fellowships, year after year, and a fellow may return.
    parts += dict.fromkeys(x for r in fellowships(p) for x in (r["title"], r["extra"].get("description"), advisor_line(mentors(r)), r["abstract"], *names(students(r))))
    for card in (c["card"] for c in p["cards"]):
        parts += card["fields"] + card["concepts"] + card["queries"]
        parts += [f"{k} {v}" for k, v in card["acronyms"].items()]
    return "\n".join(x for x in parts if x)


def years(p: dict) -> set[int]:
    return {r["year"] for r in p["records"]}


def browse_orders(projects: list[dict]) -> dict[frozenset[str], list[int]]:
    """Project positions in browse order for each set of source filters, the
    empty set being no filter; see the module docstring."""
    def newest_first(keep, year) -> list[int]:
        ids = [i for i, p in enumerate(projects) if keep(p)]
        return sorted(ids, key=lambda i: (-year(projects[i]), hashlib.sha1(projects[i]["id"].encode()).hexdigest()))

    def grant_year(p: dict) -> int:
        return max(g["year"] for g in grants(p))

    def expo_year(p: dict) -> int:
        return max((e["year"] for e in p["entries"]), default=max(years(p)))

    granted = newest_first(lambda p: grants(p), grant_year)
    expo = newest_first(lambda p: not grants(p), expo_year)
    order, g, e = [], 0, 0
    while g < len(granted) or e < len(expo):
        if e == len(expo) or (g < len(granted) and (g + 1) / len(granted) <= (e + 1) / len(expo)):
            order.append(granted[g])
            g += 1
        else:
            order.append(expo[e])
            e += 1
    def thesis_year(p: dict) -> int:
        return max(r["year"] for r in p["records"] if r["kind"] == "thesis")

    def paper_year(p: dict) -> int:
        return max(r["year"] for r in p["records"] if r["source"] == "nurj")

    def fellowship_year(p: dict) -> int:
        return max(r["year"] for r in fellowships(p))

    def several(sources: tuple[str, ...]) -> list[int]:
        kept = {s for f in sources for s in FILTERS[f]}
        return newest_first(
            lambda p: any(r["source"] in kept for r in p["records"]),
            lambda p: max(r["year"] for r in p["records"] if r["source"] in kept),
        )

    one = {
        "surg": granted,
        "expo": newest_first(lambda p: p["entries"], expo_year),
        "theses": newest_first(lambda p: any(r["kind"] == "thesis" for r in p["records"]), thesis_year),
        "nurj": newest_first(lambda p: any(r["source"] == "nurj" for r in p["records"]), paper_year),
        "leopold": newest_first(fellowships, fellowship_year),
    }
    return {
        frozenset(): order,
        **{frozenset([s]): ids for s, ids in one.items()},
        **{frozenset(c): several(c) for n in range(2, len(FILTERS) + 1) for c in itertools.combinations(FILTERS, n)},
    }


def public(p: dict) -> dict:
    """What a result shows: real data and source links, nothing from the card
    but made_title, a title written for a project whose sources print none,
    which is always shown as such ("Untitled Project: <made_title>").

    {id, share, title, made_title, disciplines, records}: disciplines is
    the ids of those the project is filed under, the main one first (see
    pipeline.disciplines), and each record is {id, source, kind, year,
    title, url} with, for a grant, its students and advisors; for a thesis or
    paper, its students, advisors, abstract (None where its source gives
    none) and pdf (the url of the PDF Prowl hosts for a NURJ paper or MMSS
    thesis, or None), and for a thesis its department, academic year and, for a
    Computer Science thesis, its technical report number; for a fellowship,
    its students (the fellows) and advisors (the faculty whose project it
    is), its academic year, the description its entry gives of the project
    where it prints no title, or beside one (None otherwise), its abstract
    (what the faculty member wrote in offering the project, or None) and
    offered (the url of the document that is from, or None); and for a poster,
    its listings, each {id, title, presenters, advisors, abstract,
    url, page, abstract_source, pdf}, its url at the listing's page and pdf
    the poster Prowl hosts for it, {url, kind}, or None. A presenter who is
    one of a grant's awardees is named as the grant names them, so that the
    card shows one person once."""
    awardees = [a for g in grants(p) for a in students(g)]

    def presenter(x: dict) -> str:
        return next((f"{a['first']} {a['last']}" for a in awardees if same_person(a, x)), f"{x['first']} {x['last']}")

    def shown(r: dict) -> dict:
        out = {k: r[k] for k in ("id", "source", "kind", "year", "title", "url")}
        people = {"students": names(students(r)), "advisors": [advisor_name(a) for a in r["people"] if a["role"] == "advisor"]}
        if r["kind"] == "grant":
            return out | people
        if r["kind"] == "fellowship":
            extra = r["extra"]
            return out | people | {"academic_year": extra["academic_year"], "description": extra.get("description"), "abstract": r["abstract"], "offered": extra.get("offered", {}).get("url")}
        if r["kind"] in ("thesis", "paper"):
            extra = r["extra"] or {}
            out |= people | {"abstract": r["abstract"]}
            out["pdf"] = r.get("pdf")
            if r["kind"] == "thesis":
                out |= {"department": extra["department"], "academic_year": extra["academic_year"], "report": extra.get("report")}
            else:
                out["qa"] = extra["url_kind"].startswith("Q&A")
            return out
        listings = [
            {
                "id": e["id"],
                "title": e["title"],
                "presenters": [presenter(x) for x in e["presenters"]],
                "advisors": [advisor_name(a) for a in e["advisors"]],
                "abstract": e["abstract"],
                "url": f"{e['url']}#page={e['page']}" if e["page"] else e["url"],
                "page": e["page"],
                "abstract_source": e["abstract_source"],
                "pdf": e.get("pdf"),
            }
            for e in p["entries"]
            if e["record"] == r["id"]
        ]
        return out | {"listings": listings}

    return {
        "id": p["id"],
        "share": p["share"],
        "title": p["title"],
        "made_title": p["made_title"],
        "disciplines": p["disciplines"],
        "records": [shown(r) for r in p["records"]],
    }


def phrases(query: str) -> list[re.Pattern]:
    """A pattern for each quoted phrase of a query; see the module docstring."""
    patterns = []
    for phrase in QUOTED.findall(query):
        if words := phrase.split():
            start = r"(?<!\w)" if re.match(r"\w", words[0]) else ""
            end = r"(?!\w)" if re.search(r"\w$", words[-1]) else ""
            patterns.append(re.compile(start + r"\s+".join(map(re.escape, words)) + end, re.IGNORECASE))
    return patterns


def shown_text(p: dict) -> list[str]:
    """The texts of a project that a result shows and quoted phrases must appear in."""
    r = public(p)
    texts = [r["title"]]
    for x in r["records"]:
        texts += x.get("students", [])
        if x["kind"] in ("thesis", "paper"):
            texts += [x["title"], x["abstract"], ", ".join(x["advisors"])]
        if x["kind"] == "fellowship":
            texts += [x["title"], x["description"], x["abstract"], ", ".join(x["advisors"])]
        for e in x.get("listings", []):
            texts += [e["title"], e["abstract"], ", ".join(e["advisors"]), *e["presenters"]]
    return [t for t in texts if t]


def rrf(scores: np.ndarray, floor: float) -> np.ndarray:
    """Reciprocal-rank credit for each project scoring above floor."""
    hits = np.flatnonzero(scores > floor)
    order = hits[np.argsort(-scores[hits], kind="stable")]
    credit = np.zeros(len(scores))
    credit[order] = 1 / (RRF_K + np.arange(1, len(order) + 1))
    return credit


class Index:
    def __init__(self, strict: bool = True) -> None:
        """strict: refuse to start when the index's rows are not exactly the
        projects' (see pipeline.projects.rows); otherwise use its rows as
        they are, matched to projects by owner."""
        self.projects = load_projects()
        # A NURJ paper's PDF, and an MMSS thesis's paper, as files.prowl.nu
        # serves them (see pipeline.nurj_pdfs and pipeline.mmss_pdfs). An MMSS
        # thesis without one links the library, labelled as having no paper,
        # so every paper the library has must be hosted.
        pdfs = {r["work"]: r["url"] for r in map(json.loads, (DATA_DIR / "nurj_pdfs.jsonl").open()) if r.get("lead")}
        papers = {r["source"]: r["url"] for r in map(json.loads, (DATA_DIR / "mmss_pdfs.jsonl").open())}
        posters = {r["forager_id"]: r for r in map(json.loads, (DATA_DIR / "expo_pdfs.jsonl").open())}
        hosted = {r["year"] for r in posters.values()}
        for p in self.projects:
            for r in p["records"]:
                if r["source"] == "nurj":
                    r["pdf"] = pdfs.get(r["id"])
                elif r["kind"] == "thesis" and (r["extra"] or {}).get("paper"):
                    r["pdf"] = papers.get(r["url"])
                    if strict and not r["pdf"]:
                        raise SystemExit(f"{r['id']}'s paper is not in data/mmss_pdfs.jsonl; rerun pipeline.mmss_pdfs")
            # An Expo listing's ForagerOne poster, as files.prowl.nu serves it
            # (see pipeline.expo_pdfs), for the years it hosts, as a poster,
            # slides or a document.
            for e in p["entries"]:
                poster = posters.get(e["forager_id"]) if e["forager_id"] else None
                if strict and e["forager_id"] and e["year"] in hosted and not poster:
                    raise SystemExit(f"{e['id']}'s poster is not in data/expo_pdfs.jsonl; rerun pipeline.expo_pdfs")
                e["pdf"] = {"url": poster["url"], "kind": poster["kind"]} if poster and poster["url"] else None
        index_rows = [json.loads(line) for line in (INDEX_DIR / "vectors.jsonl").open()]
        expected = {row for p in self.projects for row in rows(p)}
        if strict and {(r["id"], r["kind"], r["text"]) for r in index_rows} != expected:
            raise SystemExit(f"{INDEX_DIR} does not match the cards; rerun pipeline.embed")

        vecs = np.load(INDEX_DIR / "vectors.npy").astype(np.float32)
        self.vecs = vecs / np.linalg.norm(vecs, axis=1, keepdims=True)
        self.position = {p["id"]: i for i, p in enumerate(self.projects)}
        owner = {c["owner"]: i for i, p in enumerate(self.projects) for c in p["cards"]}
        self.row_project = np.array([owner[r["id"]] for r in index_rows])
        self.row_is_doc = np.array([r["kind"] in ("doc", "summary") for r in index_rows])
        # The document and summary rows on their own, which every project
        # page compares its project against (see similar).
        self.doc_vecs = self.vecs[self.row_is_doc]
        self.doc_project = self.row_project[self.row_is_doc]
        self.has_vectors = np.array([bool(p["cards"]) for p in self.projects])

        # Every record and listing of a project leads to it by its number. A
        # row is live when its id's entry still has its key; others are
        # numbers whose entry is gone (see pipeline.share_ids).
        current = sorted(share_ids.entries(), key=lambda e: e["id"])
        keys = dict(zip((e["id"] for e in current), share_ids.keys(current)))
        share = {r["id"]: r["number"] for r in share_ids.load_rows() if keys.get(r["id"]) == r["key"]}
        self.by_number = {}
        for i, p in enumerate(self.projects):
            for id in dict.fromkeys([r["id"] for r in p["records"]] + [e["id"] for e in p["entries"]]):
                if id not in share:
                    raise SystemExit("data/share_ids.jsonl does not cover every record; rerun pipeline.share_ids")
                self.by_number[share[id]] = i
            p["share"] = share[p["id"]]

        self.bm25 = bm25s.BM25(k1=BM25_K1)
        self.bm25.index(bm25s.tokenize([fold(bm25_text(p)) for p in self.projects], stopwords="en", stemmer=stemmer, show_progress=False), show_progress=False)

        # filed[i, j]: project i is filed under discipline j of disciplines.IDS.
        # main[i]: the j of its main discipline, or -1 when it has none.
        table = disciplines.load()
        if strict and (pending := disciplines.pending(self.projects, table)):
            raise SystemExit(f"{len(pending)} projects are not filed under disciplines; rerun pipeline.disciplines")
        column = {d: j for j, d in enumerate(disciplines.IDS)}
        self.filed = np.zeros((len(self.projects), len(column)), dtype=bool)
        self.main = np.full(len(self.projects), -1)
        for i, p in enumerate(self.projects):
            p["disciplines"] = disciplines.of(p, table)
            if columns := [column[d] for d in p["disciplines"]]:
                self.filed[i, columns] = True
                self.main[i] = columns[0]

        self.browse_orders = browse_orders(self.projects)
        self.shown = [shown_text(p) for p in self.projects]
        self.acronyms = acronyms.expansions()
        self.people = People(self.projects)

        self.model = SentenceTransformer(QUERY_MODEL, revision=QUERY_MODEL_REVISION, trust_remote_code=True, truncate_dim=DIM, device="cpu")

    def embed(self, query: str) -> np.ndarray:
        return self.model.encode_query(query, normalize_embeddings=True)

    def expand(self, query: str) -> str:
        """The query with the expansions of its acronyms appended, for the dense side."""
        return acronyms.expand(query, self.acronyms)

    def dense_scores(self, query: str) -> np.ndarray:
        """Per-project dense score; -inf for projects without vectors."""
        sims = self.vecs @ self.embed(query)
        doc = np.full(len(self.projects), -np.inf)
        np.maximum.at(doc, self.row_project[self.row_is_doc], sims[self.row_is_doc])
        best_query = np.full(len(self.projects), -np.inf)
        np.maximum.at(best_query, self.row_project[~self.row_is_doc], sims[~self.row_is_doc])
        return np.maximum(W_DOC * doc, W_QUERY * best_query)

    def project(self, number: int) -> dict | None:
        """The project a share number leads to, if any."""
        i = self.by_number.get(number)
        return None if i is None else self.projects[i]

    def similar(self, p: dict, n: int = 5) -> list[dict]:
        """The n projects most like p; see the module docstring."""
        i = self.position[p["id"]]
        if not self.has_vectors[i]:
            query = p["title"] or next((e["abstract"] for e in p["entries"] if e["abstract"]), None)
            return [x for x in self.search(query, n=n + 1)[0] if x is not p][:n] if query else []
        sims = (self.doc_vecs @ self.doc_vecs[self.doc_project == i].T).max(axis=1)
        best = np.full(len(self.projects), -np.inf)
        np.maximum.at(best, self.doc_project, sims)
        best[i] = -np.inf
        return [self.projects[j] for j in np.argsort(-best, kind="stable")[:n]]

    def offered(self, top: list[int], main: bool = False) -> list[str]:
        """The disciplines of these projects, or with main their main ones,
        the commonest first and, of two as common, the one met first."""
        if not len(top):
            return []
        filed = self.filed[top]
        if main:
            filed = filed & (self.main[top][:, None] == np.arange(filed.shape[1]))
        counts = filed.sum(axis=0)
        return [disciplines.IDS[j] for j in np.lexsort((filed.argmax(axis=0), -counts)) if counts[j]]

    def empty(self, ranked: list[int]) -> list[str]:
        """The disciplines none of these projects are filed under."""
        held = self.filed[np.asarray(ranked, dtype=int)].any(axis=0)
        return [d for d, some in zip(disciplines.IDS, held) if not some]

    def search(
        self,
        query: str,
        sources: tuple[str, ...] = (),
        year_range: tuple[int, int] | None = None,
        n: int = 20,
        offset: int = 0,
        chosen: tuple[tuple[str, ...], ...] = (),
    ) -> tuple[list[dict], int, list[str], list[str], dict | None]:
        """The n projects after the first offset matching the filters, ranked
        for the query, or in browse order when it is empty; how many match in
        all; the disciplines to offer; the empty ones; and the parts
        the results are in (see the module docstring and parts). sources is the source filters to keep, any of them; empty
        keeps every source. The sources and years keep a project with a record
        that meets both: a grant from one year and a paper from another is not
        a grant from the paper's year. chosen is the choices of
        discipline, each the ids of the disciplines that meet it, to keep the
        projects that meet any; empty keeps every project."""
        choices = tuple(tuple(disciplines.IDS.index(d) for d in choice) for choice in chosen)

        def page(ranked: list[int], offered: list[str], browsing: bool = False) -> tuple[list[dict], int, list[str], list[str], dict | None]:
            empty = self.empty(ranked)
            ranked, held = parts(self.filed, choices, ranked, browsing)
            return [self.projects[i] for i in ranked[offset : offset + n]], len(ranked), offered, empty, held

        kept = {s for f in sources for s in FILTERS[f]}
        keep = np.array([
            any(
                (not sources or r["source"] in kept)
                and (year_range is None or year_range[0] <= r["year"] <= year_range[1])
                for r in p["records"]
            )
            for p in self.projects
        ])
        quoted = phrases(query)
        if quoted:
            keep &= np.array([all(any(q.search(t) for t in texts) for q in quoted) for texts in self.shown])
            query = re.sub(f"[{QUOTE_MARKS}]", " ", query)
        if not query.strip():
            order = [i for i in self.browse_orders[frozenset(sources)] if keep[i]]
            return page(order, self.offered(order, main=True), browsing=True)
        # The tokenizer drops stopwords and one-character words, which can
        # leave nothing to score ("a", "the"); the dense side still ranks.
        tokens = tokenize([query])[0]
        bm25 = np.where(keep, self.bm25.get_scores(tokens), 0.0) if tokens else np.zeros(len(self.projects))
        dense = np.where(keep, self.dense_scores(self.expand(query)), -np.inf)
        fused = rrf(bm25, 0.0) + rrf(dense, -np.inf)
        # Projects without vectors stand in their BM25 rank for the dense one,
        # so a BM25-only match is not outranked for lack of vectors.
        fused[~self.has_vectors] *= 2
        # A query that names someone puts their projects first (see
        # people.People.pins): by how well the name matched, then by the
        # ranking on any other words, or, for a name alone, most recent first.
        pins, more_words = self.people.pins(query)
        pinned = sorted(
            (i for i in map(self.position.get, pins) if keep[i]),
            key=lambda i: (-pins[self.projects[i]["id"]], 0 if more_words else -max(years(self.projects[i])), -fused[i]),
        )
        taken = set(pinned)
        ranked = pinned + [i for i in np.argsort(-fused, kind="stable") if fused[i] > 0 and i not in taken]
        if quoted:
            taken |= set(ranked)
            ranked += [i for i in self.browse_orders[frozenset()] if keep[i] and i not in taken]
        return page(ranked, self.offered(ranked[:FACET_N]))

    def named(self, query: str) -> dict[str, list[str]]:
        """For each project search puts first because the query names someone
        (see people.People.named), the names printed on it that it took for
        them. Quote marks are dropped, as search drops them."""
        return self.people.named(re.sub(f"[{QUOTE_MARKS}]", " ", query))


def parts(filed: np.ndarray, choices: tuple[tuple[int, ...], ...], ranked: list[int], by_match: bool) -> tuple[list[int], dict | None]:
    """The projects of ranked that meet any of the choices, each the columns
    of filed (projects by disciplines) that meet it: those that meet them all
    first, then the rest, each part in ranked's order, or with by_match the
    rest by how many they meet, the most first. And, for two choices or
    more, {"of", "all", "any"}: how many choices there are, how many projects
    meet them all, and how many are the rest; None for fewer."""
    if not choices:
        return ranked, None
    met = np.sum([filed[:, list(columns)].any(axis=1) for columns in choices], axis=0)
    every = [i for i in ranked if met[i] == len(choices)]
    rest = [i for i in ranked if 0 < met[i] < len(choices)]
    if by_match:
        rest.sort(key=lambda i: -met[i])
    return every + rest, {"of": len(choices), "all": len(every), "any": len(rest)} if len(choices) > 1 else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("query")
    parser.add_argument("--source", nargs="+", choices=FILTERS, default=[])
    parser.add_argument("--years", nargs=2, type=int, metavar=("FROM", "TO"))
    parser.add_argument("--discipline", nargs="+", choices=disciplines.IDS, default=[], metavar="ID")
    parser.add_argument("-n", type=int, default=10)
    args = parser.parse_args()

    results, total, offered, _, _ = Index().search(args.query, tuple(args.source), tuple(args.years) if args.years else None, args.n, chosen=tuple((d,) for d in args.discipline))
    for rank, p in enumerate(results, 1):
        tags = [f"{TAGS[r['source']]} {r['year']}" for r in p["records"]]
        print(f"{rank:2}. {p['title'] or '(untitled)'}  [{', '.join(tags)}]")
    print(f"{total} in all; disciplines offered: {', '.join(offered)}")


if __name__ == "__main__":
    main()

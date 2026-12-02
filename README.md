# Prowl

Search engine for Northwestern undergraduate research, live at [prowl.nu](https://prowl.nu): [SURG](https://undergradresearch.northwestern.edu/funding/surg/) and Academic Year URG grants, [Expo](https://undergradresearch.northwestern.edu/share/expo/) and Symposium posters, honors theses, NURJ papers and Leopold fellowships, from 1980 to 2026. Search by topic, method, field or person, and filter by source, years and discipline.

## How search works

Each piece of work is one record, read from the sources' own pages, programs and PDFs: title, people, advisors, abstract and links back to the source. A result shows only those, with links to check them.

Ranking fuses two searches:

- BM25 over the records' text.
- Dense retrieval over embeddings made with Voyage AI (`voyage-4-large` for the index; `voyage-4-nano`, run on the server, for queries).

A language model wrote a search card for each project, holding the fields, concepts and searches that would find it, plus the acronyms it uses. The cards feed both searches but are never shown. The disciplines each project is filed under were also read off its records by a language model.

## Layout

- `backend/`: the FastAPI app (`app.py`, `search.py`) and the data pipeline (`pipeline/`), which fetches, parses, links, cards and embeds the sources.
- `frontend/`: the React and Vite app.
- `data/`: raw sources (`raw/`), parsed records (`records/`), generated cards and filings (`generated/`) and the search index (`index/`).
- `prompts/`: the briefs the cards, filings and link judgements were written under.

## Running it locally

```sh
git clone https://github.com/ishanjmukherjee/prowl
cd prowl/backend && uv sync && uv run uvicorn app:app --port 8000
cd prowl/frontend && npm ci && npm run dev   # proxies /api to port 8000
```

A clone downloads about 400 MB, most of it the search index. The raw sources (about 2.4 GB) and the PDFs the site hosts stay in Git LFS and are left out of clones; `.lfsconfig` says how to fetch them.

The query log and feedback form need `DATABASE_URL`. Search works without it.

## Deployment

Pushes to `main` deploy to Railway from the `Dockerfile`.

## More

`AGENTS.md` documents each source, the pipeline, the query log, feedback, analytics and the roadmap in detail.

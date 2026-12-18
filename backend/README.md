# Cartographe — backend

Python / FastAPI / Postgres. Ingests a crawl from the Android app, stores the versioned graph,
serves the tree. Diff engine + AI annotation are later milestones (see `docs/ROADMAP.md`).

## Layout
```
app/
├── config.py    settings (CARTOGRAPHE_DATABASE_URL)
├── db.py        engine + session + Base
├── models.py    SQLAlchemy tables (mirror docs/DATA_MODEL.md)
├── schemas.py   the upload contract (CrawlIn) + responses
├── ingest.py    upsert network, persist nodes/edges, compute status (DESIGN §7)
└── main.py      FastAPI app: POST /crawls, GET /crawls/{id}/tree, /health
tests/           pytest against the cartographe_test database
```

## Setup (uv)
```bash
cd backend
uv sync                                  # install deps
createdb cartographe                     # dev DB (once)
createdb cartographe_test                # test DB (once)
uv run uvicorn app.main:app --reload --port 8000
```
Override the DB with `CARTOGRAPHE_DATABASE_URL` (default `postgresql+psycopg://localhost/cartographe`).

## Endpoints
- `GET  /health` → `{"status":"ok"}`
- `POST /crawls` → ingest a crawl (the app's CrawlResult JSON); returns id + computed status.
- `GET  /crawls/{id}/tree` → the stored nodes + edges for that crawl.

Status (derived from the graph, docs/DESIGN.md §7): `complete` = no PENDING_AI/UNKNOWN nodes and
every non-terminal node has an outgoing edge; otherwise `partial`. Only `complete` snapshots are
diff baselines.

## Checks
```bash
uv run pytest        # 5 tests
uv run ruff check app tests
uv run mypy app
```

## Upload from the phone
In the app, set the Backend URL field to `http://<your-laptop-ip>:8000/crawls` (same Wi-Fi).
The app uploads the redacted map after a crawl finishes. Cleartext HTTP is allowed in the debug
build for local dev.

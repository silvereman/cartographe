# Cartographe

Cartographe maps USSD menus automatically. In Burkina Faso, as in most of West Africa, mobile
money and telecom services live behind USSD codes (`*555#`, `*128#`), and nobody publishes the
menus behind them. Operators change them without notice: a new promotion appears, an option
moves, a fee screen gets an extra step. Businesses that depend on those menus find out when a
customer complains.

An Android agent walks each menu tree on a real SIM, stops at the PIN prompt, and uploads what
it saw. This repository holds the backend that turns those uploads into a versioned map and
reports **what changed overnight**.

This is the public part of a personal project. The Android crawler isn't published.

## What the backend does

- **Ingests** crawl uploads (screens, inputs, edges) into a versioned graph per network.
- **Diffs** complete snapshots and produces a "what changed" feed, with a short summary in French.
- **Classifies with rules first, AI second.** A denylist and regexes handle most screens. Only
  the screens they can't classify go to a model (Claude Haiku), and every verdict is cached on
  the screen's `state_hash`, so the same screen never costs a second call.
- **Never lets the AI authorise a PIN.** Every AI verdict is re-checked against the denylist on
  the server, and the stricter verdict wins. See [`docs/SAFETY.md`](docs/SAFETY.md).
- **Schedules work for a fleet of phones**: patch crawls re-visit only the paths that need it,
  discovery sweeps find new root codes, and webhooks notify subscribers of changes.

## Stack

Python 3.11 · FastAPI · SQLAlchemy 2 · PostgreSQL · Pydantic v2 · Anthropic SDK · NetworkX.
`mypy --strict` and `ruff` are clean; `pytest` runs 81 tests.

```bash
cd backend
uv sync
uv run pytest -q
uv run mypy app
```

## Safety rules

1. Never type a PIN. A PIN or confirmation screen ends the path.
2. Rules run before the AI, and the AI can make a screen stricter, never looser.
3. Balances, names and phone numbers are redacted on the device before upload.
4. Only complete snapshots are compared, so a half-finished crawl never reports false changes.

## Docs

- [`docs/SAFETY.md`](docs/SAFETY.md): money and privacy invariants.
- [`docs/AI_ANNOTATION_PROTOCOL.md`](docs/AI_ANNOTATION_PROTOCOL.md): when the model is called and how its answer is checked.
- [`docs/DATA_MODEL.md`](docs/DATA_MODEL.md): the schema.
- [`docs/GLOSSARY.md`](docs/GLOSSARY.md): the terms the code uses.

Some code comments refer to design and roadmap documents that stay private.

## Working with coding agents

The repository includes the instructions I give coding agents: [`CLAUDE.md`](CLAUDE.md) and
path-scoped rules in [`.claude/rules/`](.claude/rules/). They keep the safety rules and the
vocabulary in front of the agent while it works.

## License

All rights reserved. You're welcome to read the code. Please ask before reusing it.

Silvère Waongo · [waongo.dev](https://waongo.dev)

---
paths:
  - "backend/**"
---

# Backend rules (Python / FastAPI / Postgres, `backend/`)

Loads only when working in the backend. See `docs/ARCHITECTURE.md` §B,
`docs/AI_ANNOTATION_PROTOCOL.md`, `docs/DATA_MODEL.md`.

- **Schema follows `docs/DATA_MODEL.md`.** SQLAlchemy models mirror those tables; changes go
  through a migration and update the doc in the same change.
- **AI annotation is batched + deduped by `state_hash`.** Never one call per node; collapse to
  one call per unique unseen state, write to the `annotations` cache. A cache hit = zero calls.
- **Server-side denylist re-check is mandatory.** Before accepting any AI verdict, re-check the
  screen against the PIN/confirmation denylist (`docs/SAFETY.md` §2). If it's a gate, force
  `stop`/`terminal` and discard the model's verdict. The model can downgrade risk, never
  authorise a PIN.
- **Confidence gating** per `AI_ANNOTATION_PROTOCOL.md`: ≥0.80 use; 0.50–0.80 use + flag
  `needs_review`; <0.50 leave `PENDING_AI` / escalate.
- **Model:** Claude Haiku (`claude-haiku-4-5-20251001`) via the Anthropic SDK. Strict JSON
  output schema; the model never returns a real dummy value (only `dummy_kind`).
- **Diff only `complete` vs `complete`** snapshots (`crawls.status`). Enforce in the diff job.
- **networkx** for graph load/diff; load a crawl's `nodes`+`edges` into a DiGraph on demand.
- **Trust the ledger:** derive crawl `status` and diffs from the stored nodes/edges, not from
  cached counters.
- ruff + mypy clean; `pytest` for tests; never paste a real balance/MSISDN into a fixture.

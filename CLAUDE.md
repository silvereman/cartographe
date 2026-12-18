# CLAUDE.md · Cartographe backend

Autonomous USSD menu mapper. An Android agent crawls a network's USSD tree, captures every
screen, and reports a **versioned graph** to this backend. **The diff is the product**: what
changed overnight (new promotions, moved codes).

Read before working:
@docs/GLOSSARY.md
@docs/SAFETY.md

Read on demand: `docs/AI_ANNOTATION_PROTOCOL.md`, `docs/DATA_MODEL.md`.

## Orientation
- **Dumb deterministic crawler, smart cached AI.** No AI in the on-device loop. The model
  (Claude Haiku) only annotates screens the rules couldn't classify, and verdicts are cached on
  `state_hash`, so the same screen never hits the model twice.
- **Use the glossary's terms exactly** (`screen, state, node, edge, path, frontier, gate,
  leaf, PENDING_AI`). Code and docs must agree.

## Load-bearing rules
1. **Money safety comes first.** A `PIN_GATE` or `CONFIRMATION` screen is terminal. Nothing
   in this backend may instruct a device to type into one.
2. **Denylist first.** PIN and confirmation keywords match before any field or menu detection.
   A gate is a gate whatever else the screen says. (`SAFETY.md`)
3. **The AI may make a verdict stricter, never authorise a PIN.** Every AI verdict is re-checked
   against the denylist here; the stricter verdict wins. (`AI_ANNOTATION_PROTOCOL.md`)
4. **No PII.** Uploads arrive redacted. Never store a PIN; never put a real balance or phone
   number in code, tests or commits.
5. **`state_hash` drives loop detection and the AI cache.** Don't change masking casually; it
   has the most tests.
6. **Only `complete` snapshots are diff baselines**: empty frontier, zero `PENDING_AI`, and an
   outgoing edge on every non-terminal node.
7. **French first** for anything an operator or user reads.

## Conventions
- `ruff` and `mypy --strict` stay clean; tests in `pytest`; SQLAlchemy models match `DATA_MODEL.md`.
- Commits: imperative subject.
- Path-scoped rules live in `.claude/rules/` and load only when you touch matching files.

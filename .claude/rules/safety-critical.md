---
paths:
  - "app/classify/**"
  - "app/redact/**"
  - "app/identity/**"
  - "backend/annotate/**"
---

# Safety-critical paths

These modules govern whether money can move, whether a PIN can be typed, and whether PII can
leak. **Read `docs/SAFETY.md` in full before editing here.** Treat every change as
review-required against `docs/SAFETY.md` §7.

Hard rules (do not regress):
- Denylist (PIN/confirmation) is evaluated **before** field/menu detection.
- `PIN_GATE`/`CONFIRMATION` never call `type_and_send`; they close the dial.
- No PIN value (dummy or real) ever reaches the DB or the upload payload.
- Redaction runs on `screen_text` before it is persisted or uploaded.
- AI verdicts are re-checked against the denylist server-side; the stricter verdict wins.
- Dummy values come from per-network config, never inline literals.

When you change anything here, state in your summary which `SAFETY.md` §7 checklist items you
re-verified.

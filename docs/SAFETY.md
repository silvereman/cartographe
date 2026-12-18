# Cartographe — Safety, Money & Privacy Rules

These are the **non-negotiable invariants**. Any code touching the crawl loop, the
classifier, or the upload path must preserve every rule here. When in doubt, do not move
value and do not upload PII.

## 1. The money-safety prime invariant

> **Never type a PIN. Never complete a transaction.**

- `PIN_GATE` and `CONFIRMATION` are **terminal**. The crawler captures the screen, **closes
  the dial entirely** (does not type, does not attempt to back out), and replays from root to
  the next branch.
- Money in USSD moves only *after* the PIN. Because we never type the PIN, traversing a
  transaction branch (operator → beneficiary → amount → **[GATE: stop]**) moves **no value**.
- Amount and phone fields are traversable with **dummy values** only — they don't move money
  alone. The gate stops completion regardless of what dummy was entered.

## 2. Denylist-first classification (precedence)

Classification is evaluated in this fixed order; the **first** match wins:

1. **Denylist (gates):** `code secret`, `code pin`, `votre pin`, `mot de passe`,
   `code confidentiel`, `confirmer`, `valider`, and `1=Oui/2=Non` immediately preceding a
   money verb (`payer`, `transférer`, `retirer`, `envoyer`). → `PIN_GATE` / `CONFIRMATION`.
2. Field detectors: `AMOUNT_FIELD`, `PHONE_FIELD`.
3. `MENU`.
4. `INFO_LEAF`.
5. `UNKNOWN` → `PENDING_AI`.

The denylist is matched on **accent-stripped, lowercased** text, against the **raw** screen
(before any other classification), so a gate can never be misread as a menu.

## 3. AI safety override

The backend AI annotation pass (Haiku) may resolve `PENDING_AI` screens, but:

- The AI may **downgrade** risk — e.g. "this `PENDING_AI` is actually a plain `MENU`."
- The AI may **never authorise** typing into a `PIN_GATE` or `CONFIRMATION`. If the AI returns
  `action: type` for a screen that the **denylist** flags (re-checked server-side), the
  server **discards** the AI verdict and keeps the screen terminal.
- Denylist re-check happens **server-side at annotation time**, as defense in depth, in case
  the on-device classifier and the server disagree. The stricter verdict always wins.

## 4. PIN is never persisted, anywhere

We never type a PIN, so there is nothing to store — but to be explicit: no PIN value, dummy or
real, is ever written to the on-device DB, the upload payload, or the backend.

## 5. Privacy / PII redaction (on-device, before upload)

Screens can contain a user's **balance, name, MSISDN, transaction history**. Before any data
leaves the phone:

- Mask currency amounts → `<AMT>`, MSISDNs → `<MSISDN>`, names → `<NAME>`, dates → `<DATE>`,
  long digit runs → `<NUM>` in the stored `screen_text`. (Same masking primitives as
  `state_hash`; see `DESIGN.md` §6.)
- Upload only **menu structure + static text**. The product needs the *shape* of the tree and
  the *labels*, never a specific user's data.
- Screenshots are uploaded **only** for `PENDING_AI` screens, and only after the same on-image
  redaction (or, simpler for MVP: send redacted text only, no screenshot).
- This matters doubly because the tool may run on a **client's device** with their real SIM.

## 6. Carrier etiquette

- Crawl only **public informational** menus and **transaction-shape** menus (to the gate) on
  SIMs we control or are authorised to use.
- Path-replay over many short sessions naturally throttles dialing; add an explicit inter-dial
  backoff. Do not hammer a network.
- Respect any operator terms; this is a mapping/monitoring tool, not an abuse tool.

## 7. What a code reviewer must check on any change to the crawl path

- [ ] Denylist is still evaluated **before** field/menu detection.
- [ ] `PIN_GATE`/`CONFIRMATION` paths still **close the dial** and never call `type_and_send`.
- [ ] No PIN value can reach the DB or the upload payload.
- [ ] Redaction runs on `screen_text` before it's persisted/uploaded.
- [ ] AI verdicts are re-checked against the denylist server-side; stricter wins.
- [ ] Dummy values come from per-network config, never hardcoded inline.

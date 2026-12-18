# Cartographe — AI Annotation Protocol (the crawler↔AI contract)

The AI does **not** drive the crawl live. It annotates parked screens between passes; the
crawler obeys cached annotations deterministically. This is the O(N)→O(1) cost collapse — the
intelligence accumulates on the graph, not in repeated calls.

## When the AI is called

Only for nodes with `kind = PENDING_AI` or `UNKNOWN` that have **no cached annotation** for
their `state_hash`. Everything else is handled deterministically, for free.

- **Batched**, between crawl passes — never mid-session.
- **Cached** on `state_hash` in the `annotations` table; a hit means **zero** model calls.
- **Model:** Claude Haiku (`claude-haiku-4-5-20251001`) — screen classification is an easy
  task; tiered escalation to Sonnet is a future option for low-confidence cases only.

## Request (backend → model)

For each parked screen, send the **redacted** static text (and optionally a redacted
screenshot). Prompt asks for a single JSON object. Keep the system prompt terse and the
output schema strict.

Inputs provided to the model:
```json
{
  "network": "Orange Money BF",
  "path": "*128#>3>2",
  "screen_text": "Entrez le montant a transferer:",   // already redacted
  "parent_kind": "MENU",
  "siblings": ["1. Depot", "2. Retrait", "3. Transfert"]  // context, optional
}
```

## Response schema (model → backend) — strict

```json
{
  "kind": "AMOUNT_FIELD",            // one of: MENU | AMOUNT_FIELD | PHONE_FIELD | PIN_GATE | CONFIRMATION | INFO_LEAF
  "action": "type",                  // "type" | "stop"
  "dummy_kind": "amount",            // "amount" | "phone" | null  (which dummy to pull from network config)
  "then": "continue",                // "continue" | "terminal"
  "confidence": 0.0,                 // 0..1
  "reason": "string, <=140 chars"
}
```

Rules the **backend enforces** on the response (the model is not trusted blindly):

1. **Denylist re-check (server-side).** If the screen matches the PIN/confirmation denylist
   (`SAFETY.md` §2), force `kind ∈ {PIN_GATE, CONFIRMATION}`, `action = stop`,
   `then = terminal` — **discard** any conflicting model verdict. The model can downgrade
   risk, never authorise a PIN.
2. **No dummy value in the response.** The model only names *which kind* of dummy
   (`dummy_kind`); the actual value comes from per-network config server-side. The model never
   sees or chooses real-looking inputs.
3. **Confidence gating.**
   - `confidence ≥ 0.80` → write annotation, crawler uses it next pass.
   - `0.50 ≤ confidence < 0.80` → write annotation **but** mark `needs_review = true`
     (surfaced in the viewer; optional human confirm). Crawler may still use it for
     non-gate kinds.
   - `confidence < 0.50` → **do not** auto-act; leave node `PENDING_AI`, queue for human or
     for a tiered Sonnet pass.
4. **Idempotent + cached.** Write to `annotations` keyed on `state_hash`. A second crawl that
   meets the same state reads the cache → no model call.

## What the crawler does with an annotation (next pass)

| annotation | crawler action |
|---|---|
| `kind=MENU` | parse options, push children (it wasn't really stuck) |
| `kind=AMOUNT_FIELD/PHONE_FIELD, action=type` | pull dummy from network config, `type_and_send`, push child; if rejected → mark `input_rejected` |
| `kind=PIN_GATE/CONFIRMATION` or `action=stop` | mark terminal, never type, close dial |
| `kind=INFO_LEAF` | mark leaf |
| no annotation / `confidence<0.50` | stay `PENDING_AI`, escalate |

## Cost model

- Pass 1: many `PENDING_AI` → one batched Haiku call per *unique* `state_hash` (dedup first).
- Pass 2: most resolved from cache; only genuinely new states call the model.
- Steady state (pass 3+): near-zero calls; the model is touched only when a **network changes
  its menus** and introduces a new unseen state — which is exactly the event the diff feed
  wants to surface anyway. The AI cost tracks novelty, not crawl size.

## Versioning

This protocol is versioned (`protocol_version` stored on each annotation). Changing the schema
or the safety rules bumps the version; old annotations remain valid until re-crawled.

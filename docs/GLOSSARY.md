# Cartographe — Glossary (canonical vocabulary)

Use these terms exactly, in docs and in code. Where a code identifier is implied it's given in `backticks`.

| Term | Meaning |
|---|---|
| **Screen** | One USSD dialog as rendered by the network: the raw text shown in response to a dial or an input. The atomic unit the crawler reads. |
| **Static text** | The part of a screen invariant across users and time: title, option labels, prompts. Drives identity. |
| **Dynamic text** | The part that varies: balances, names, dates, MSISDNs, session IDs, OTP-like tokens. Masked before hashing; redacted before upload. |
| **State** (`state_hash`) | A screen's identity = sha256 of its masked static text **plus** its option structure. Two screens with the same `state_hash` are "the same state" for loop detection and AI caching. |
| **Node** | A recorded visit to a state at a given `path` in a given `crawl`. Stored in `nodes`. A node has a `kind`. |
| **Edge** | A traversal from one node to the next: the `digit` pressed (for a menu) or the `input` typed (for a field). Stored in `edges`. May be a `is_loop` back-edge. |
| **Path** | The root-relative sequence of inputs to reach a node, e.g. `*128#>3>2`. Used to **replay** to that node in a fresh session. |
| **Frontier** | The set of unexplored paths still to visit. **Persisted on-device (SQLite)** so a crash resumes. DFS = LIFO. |
| **Replay** | Re-dialing `root_code` and re-pressing each input in a `path` to reach a node, because the prior session has died. |
| **Visited set** | The set of `state_hash`es already recorded in this crawl. A repeat → a `is_loop` edge, not a new node. |
| **Kind** | A node's classification: `MENU`, `AMOUNT_FIELD`, `PHONE_FIELD`, `PIN_GATE`, `CONFIRMATION`, `INFO_LEAF`, `PENDING_AI`. |
| **Terminal** | A node the crawler does not descend from: `PIN_GATE`, `CONFIRMATION` (safety), or `INFO_LEAF` (nothing to descend). |
| **Leaf** | A terminal `INFO_LEAF` — a genuine end of a branch (a balance, a promo blurb), not a safety stop. |
| **Gate** | A terminal safety stop — `PIN_GATE` or `CONFIRMATION`. Captured, never typed into. |
| **PENDING_AI** | A screen the deterministic classifier couldn't resolve; parked for the backend AI annotation pass. |
| **Annotation** | The AI's verdict on a state (kind + prescribed action + dummy value), cached on `state_hash` and reused across crawls without re-calling the model. |
| **Pass** | One overnight crawl run. Pass 1 → `partial`; backend annotates; pass 2 → `complete`; pass 3 → zero AI calls. |
| **Snapshot** | One `crawls` row = the full graph captured by one crawl. The unit that gets diffed. |
| **Crawl status** | `running` / `partial` / `complete`. Only `complete` snapshots are diff baselines. |
| **Diff** | The delta (added / removed / changed nodes) between two `complete` snapshots of the same network. The product. |
| **Denylist** | The PIN/confirmation keyword set, matched FIRST in classification; a match makes a screen a `gate` regardless of other content. |
| **Redaction** | On-device masking of PII (balances, names, MSISDNs) in `screen_text` before upload. Shares masking primitives with `state_hash`. |
| **Dummy value** | A valid-looking but fake input (MSISDN / amount) typed into a field to traverse a transaction branch up to the PIN wall. |

"""AI annotation pass (M4) — resolves PENDING_AI/UNKNOWN screens via Claude Haiku.

Mirrors docs/AI_ANNOTATION_PROTOCOL.md exactly:
  - Only called for nodes with no cached annotation for their state_hash (dedup first).
  - The model may downgrade risk, never authorise a PIN: every verdict is re-checked
    against the denylist server-side before it's trusted (docs/SAFETY.md §3).
  - Confidence gating: >=0.80 use; 0.50-0.80 use + needs_review; <0.50 leave PENDING_AI.
  - Idempotent: written to `annotations` keyed on state_hash, so a second crawl that
    meets the same state reads the cache instead of calling the model again.
"""

from __future__ import annotations

import json
import os
from typing import Any

from anthropic import Anthropic
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.denylist import is_gate
from app.models import Annotation, Node, StateContent

MODEL = "claude-haiku-4-5-20251001"
PROTOCOL_VERSION = 1

_UNRESOLVED_KINDS = {"PENDING_AI", "UNKNOWN"}

# Kinds the model is allowed to assert. Anything else in its response is invalid.
_VALID_KINDS = {"MENU", "AMOUNT_FIELD", "PHONE_FIELD", "PIN_GATE", "CONFIRMATION", "INFO_LEAF"}

_SYSTEM_PROMPT = """You classify USSD (mobile menu) screens for a network-mapping crawler. \
Given a screen's redacted static text, decide what kind of screen it is.

Respond with a single JSON object, no other text:
{
  "kind": "MENU" | "AMOUNT_FIELD" | "PHONE_FIELD" | "PIN_GATE" | "CONFIRMATION" | "INFO_LEAF",
  "action": "type" | "stop",
  "dummy_kind": "amount" | "phone" | null,
  "then": "continue" | "terminal",
  "confidence": 0.0-1.0,
  "reason": "<=140 chars"
}

Rules:
- PIN_GATE/CONFIRMATION: any screen asking for a PIN, secret code, password, or a yes/no
  confirmation before a money action. action=stop, then=terminal always.
- AMOUNT_FIELD/PHONE_FIELD: a free-input prompt asking for a monetary amount or a phone
  number. action=type, dummy_kind names which dummy to use; then=continue.
- MENU: a numbered list of options to choose from. action=type is not applicable to menus;
  set action="stop" and dummy_kind=null (the crawler parses MENU options itself).
- INFO_LEAF: a terminal informational message with no input and no menu (e.g. an error,
  a confirmation receipt, "service unavailable"). action=stop, then=terminal.
- You NEVER see or choose a real dummy value — only name the field kind.
- If genuinely ambiguous, use a low confidence score rather than guessing kind/action."""


def _build_user_prompt(network: str, path: str, screen_text: str, parent_kind: str | None) -> str:
    payload = {
        "network": network,
        "path": path,
        "screen_text": screen_text,
        "parent_kind": parent_kind,
    }
    return json.dumps(payload, ensure_ascii=False)


_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": sorted(_VALID_KINDS)},
        "action": {"type": "string", "enum": ["type", "stop"]},
        "dummy_kind": {
            "anyOf": [{"type": "string", "enum": ["amount", "phone"]}, {"type": "null"}],
        },
        "then": {"type": "string", "enum": ["continue", "terminal"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["kind", "action", "dummy_kind", "then", "confidence", "reason"],
    "additionalProperties": False,
}


def _call_model(
    client: Anthropic, network: str, path: str, screen_text: str, parent_kind: str | None
) -> dict[str, Any] | None:
    """Returns the parsed verdict, or None if the model declined/produced unparseable output —
    callers treat that exactly like a low-confidence verdict (stay PENDING_AI, never crash the
    whole annotation pass over one bad screen)."""
    user_prompt = _build_user_prompt(network, path, screen_text, parent_kind)
    response = client.messages.create(
        model=MODEL,
        max_tokens=256,
        system=_SYSTEM_PROMPT,
        output_config={"format": {"type": "json_schema", "schema": _RESPONSE_SCHEMA}},
        messages=[{"role": "user", "content": user_prompt}],
    )
    if response.stop_reason == "refusal":
        return None
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        return None
    try:
        result: dict[str, Any] = json.loads(text)
    except json.JSONDecodeError:
        return None
    return result


def _enforce_denylist(screen_text: str, verdict: dict[str, Any]) -> dict[str, Any]:
    """Server-side re-check (docs/SAFETY.md §3): the model may downgrade risk, never
    authorise a PIN. If the denylist flags this screen as a gate, force the gate verdict
    and discard anything the model said, regardless of its claimed confidence."""
    if is_gate(screen_text):
        return {
            "kind": "PIN_GATE",
            "action": "stop",
            "dummy_kind": None,
            "then": "terminal",
            "confidence": 1.0,
            "reason": "server-side denylist override",
        }
    return verdict


def _validate_verdict(verdict: dict[str, Any] | None) -> bool:
    if verdict is None:
        return False
    if verdict.get("kind") not in _VALID_KINDS:
        return False
    if verdict.get("action") not in {"type", "stop"}:
        return False
    if verdict.get("then") not in {"continue", "terminal"}:
        return False
    confidence = verdict.get("confidence")
    if not isinstance(confidence, (int, float)) or not (0.0 <= confidence <= 1.0):
        return False
    return True


def annotate_unresolved_nodes(session: Session, client: Anthropic | None = None) -> dict[str, int]:
    """Find every UNKNOWN/PENDING_AI node with no cached annotation for its state_hash,
    dedupe by state_hash (one model call per unique unseen state), classify, enforce the
    denylist, apply confidence gating, and write to the annotations cache.

    Returns counts for observability: unique_states, annotated, skipped_low_confidence.
    """
    client = client or Anthropic()

    unresolved = session.execute(
        select(Node, StateContent)
        .join(StateContent, Node.state_content_id == StateContent.id)
        .where(StateContent.kind.in_(_UNRESOLVED_KINDS))
    ).all()

    # Dedup by state_hash — one call per unique unseen state (the O(N)->O(1) cache).
    by_hash: dict[str, tuple[Node, StateContent]] = {}
    for n, sc in unresolved:
        by_hash.setdefault(sc.state_hash, (n, sc))

    already_cached = set(
        session.scalars(
            select(Annotation.state_hash).where(Annotation.state_hash.in_(by_hash.keys()))
        ).all()
    )
    to_classify = {h: pair for h, pair in by_hash.items() if h not in already_cached}

    annotated = 0
    skipped = 0
    for state_hash, (node, content) in to_classify.items():
        verdict = _call_model(
            client,
            network=os.environ.get("CARTOGRAPHE_NETWORK_LABEL", "unknown"),
            path=node.path,
            screen_text=content.screen_text or "",
            parent_kind=None,
        )
        if verdict is None or not _validate_verdict(verdict):
            skipped += 1
            continue

        verdict = _enforce_denylist(content.screen_text or "", verdict)
        confidence = float(verdict["confidence"])

        if confidence < 0.5:
            skipped += 1
            continue

        session.add(
            Annotation(
                state_hash=state_hash,
                kind=verdict["kind"],
                action=verdict["action"],
                dummy_kind=verdict.get("dummy_kind"),
                then_=verdict["then"],
                confidence=confidence,
                needs_review=confidence < 0.8,
                reason=verdict.get("reason"),
                model=MODEL,
                protocol_version=PROTOCOL_VERSION,
            )
        )
        annotated += 1

    session.commit()
    return {
        "unique_states": len(by_hash),
        "annotated": annotated,
        "skipped_low_confidence": skipped,
        "already_cached": len(already_cached),
    }

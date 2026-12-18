"""AI annotation pass tests — uses a fake Anthropic client (no network calls).

Covers the protocol's load-bearing guarantees (docs/AI_ANNOTATION_PROTOCOL.md):
dedup by state_hash, server-side denylist override, confidence gating, idempotent cache.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.annotate import annotate_unresolved_nodes
from app.models import Annotation, Crawl, Network, Node, StateContent


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]
    stop_reason: str = "end_turn"


class FakeAnthropic:
    """Records every call; returns the next queued verdict (or a default MENU verdict)."""

    def __init__(self, verdicts: list[dict[str, Any]] | None = None) -> None:
        self._verdicts = list(verdicts or [])
        self.call_count = 0
        self.messages = self  # so `client.messages.create(...)` resolves to self.create

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.call_count += 1
        verdict = self._verdicts.pop(0) if self._verdicts else {
            "kind": "MENU",
            "action": "stop",
            "dummy_kind": None,
            "then": "continue",
            "confidence": 0.9,
            "reason": "looks like a menu",
        }
        return _FakeResponse(content=[_FakeTextBlock(text=json.dumps(verdict))])


def _make_node(
    session: Session, crawl_id: int, network_id: int, path: str, state_hash: str, text: str
) -> Node:
    """Create-or-reuse a StateContent row for (state_hash, text), then a Node pointing at it —
    mirrors how ingest_crawl now does content-addressed storage."""
    content = session.query(StateContent).filter_by(state_hash=state_hash, screen_text=text).first()
    if content is None:
        content = StateContent(
            state_hash=state_hash, screen_text=text, kind="UNKNOWN", first_seen_crawl_id=crawl_id,
        )
        session.add(content)
        session.flush()
    node = Node(
        crawl_id=crawl_id,
        network_id=network_id,
        path=path,
        state_content_id=content.id,
    )
    session.add(node)
    session.flush()
    return node


def _seed_crawl(session: Session) -> Crawl:
    network = Network(name="Moov Money BF", operator="Moov", root_code="*555#")
    session.add(network)
    session.flush()
    crawl = Crawl(network_id=network.id, status="partial")
    session.add(crawl)
    session.flush()
    return crawl


def test_dedupes_by_state_hash(db_session: Session) -> None:
    crawl = _seed_crawl(db_session)
    agent_text = "Entrez le code Agent"
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h1", agent_text)
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>2", "h1", agent_text)  # same state
    db_session.commit()

    # Storage-level dedup: two nodes, same (state_hash, text) -> one StateContent row.
    assert db_session.query(StateContent).filter_by(state_hash="h1").count() == 1

    fake = FakeAnthropic()
    result = annotate_unresolved_nodes(db_session, client=fake)  # type: ignore[arg-type]

    assert fake.call_count == 1  # one call for the one unique state_hash
    assert result["unique_states"] == 1
    assert result["annotated"] == 1


def test_denylist_overrides_model_verdict(db_session: Session) -> None:
    crawl = _seed_crawl(db_session)
    gate_text = "Entrez votre code secret pour confirmer"
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h_gate", gate_text)
    db_session.commit()

    # Model wrongly says this is a harmless menu — server must override to PIN_GATE.
    fake = FakeAnthropic(verdicts=[{
        "kind": "MENU", "action": "type", "dummy_kind": None,
        "then": "continue", "confidence": 0.95, "reason": "x",
    }])
    annotate_unresolved_nodes(db_session, client=fake)  # type: ignore[arg-type]

    ann = db_session.query(Annotation).filter_by(state_hash="h_gate").one()
    assert ann.kind == "PIN_GATE"
    assert ann.action == "stop"
    assert ann.then_ == "terminal"
    assert ann.confidence == 1.0


def test_low_confidence_not_cached(db_session: Session) -> None:
    crawl = _seed_crawl(db_session)
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h_unsure", "???")
    db_session.commit()

    fake = FakeAnthropic(verdicts=[{
        "kind": "MENU", "action": "stop", "dummy_kind": None,
        "then": "continue", "confidence": 0.3, "reason": "x",
    }])
    result = annotate_unresolved_nodes(db_session, client=fake)  # type: ignore[arg-type]

    assert result["skipped_low_confidence"] == 1
    assert db_session.query(Annotation).filter_by(state_hash="h_unsure").first() is None


def test_malformed_model_output_skips_without_crashing(db_session: Session) -> None:
    # Regression: a model response that isn't valid JSON (or is a refusal) must be skipped,
    # not raise and take down the whole annotation pass over one bad screen.
    crawl = _seed_crawl(db_session)
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h_bad", "???")
    db_session.commit()

    class BrokenAnthropic:
        def __init__(self) -> None:
            self.messages = self
            self.call_count = 0

        def create(self, **kwargs: Any) -> _FakeResponse:
            self.call_count += 1
            return _FakeResponse(content=[_FakeTextBlock(text="not json at all")])

    broken = BrokenAnthropic()
    result = annotate_unresolved_nodes(db_session, client=broken)  # type: ignore[arg-type]

    assert broken.call_count == 1
    assert result["skipped_low_confidence"] == 1
    assert db_session.query(Annotation).filter_by(state_hash="h_bad").first() is None


def test_refusal_stop_reason_skips_without_crashing(db_session: Session) -> None:
    crawl = _seed_crawl(db_session)
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h_refused", "???")
    db_session.commit()

    class RefusingAnthropic:
        def __init__(self) -> None:
            self.messages = self

        def create(self, **kwargs: Any) -> _FakeResponse:
            return _FakeResponse(content=[], stop_reason="refusal")

    result = annotate_unresolved_nodes(db_session, client=RefusingAnthropic())  # type: ignore[arg-type]

    assert result["skipped_low_confidence"] == 1
    assert db_session.query(Annotation).filter_by(state_hash="h_refused").first() is None


def test_medium_confidence_flagged_needs_review(db_session: Session) -> None:
    crawl = _seed_crawl(db_session)
    merchant_text = "Entrez le code Marchand"
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h_mid", merchant_text)
    db_session.commit()

    fake = FakeAnthropic(verdicts=[{
        "kind": "PHONE_FIELD", "action": "type", "dummy_kind": "phone", "then": "continue",
        "confidence": 0.65, "reason": "merchant code field",
    }])
    annotate_unresolved_nodes(db_session, client=fake)  # type: ignore[arg-type]

    ann = db_session.query(Annotation).filter_by(state_hash="h_mid").one()
    assert ann.needs_review is True
    assert ann.kind == "PHONE_FIELD"


def test_already_cached_state_skips_model_call(db_session: Session) -> None:
    crawl = _seed_crawl(db_session)
    agent_text = "Entrez le code Agent"
    _make_node(db_session, crawl.id, crawl.network_id, "*555#>1", "h_cached", agent_text)
    db_session.add(Annotation(
        state_hash="h_cached", kind="PHONE_FIELD", action="type", dummy_kind="phone",
        then_="continue", confidence=0.9, model="claude-haiku-4-5-20251001",
    ))
    db_session.commit()

    fake = FakeAnthropic()
    result = annotate_unresolved_nodes(db_session, client=fake)  # type: ignore[arg-type]

    assert fake.call_count == 0  # cache hit -> zero model calls
    assert result["already_cached"] == 1


def test_annotate_endpoint(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Smoke-test the endpoint wiring with a monkeypatched annotate function.
    import app.main as main_module

    def fake_annotate(session: Session) -> dict[str, int]:
        return {
            "unique_states": 0, "annotated": 0,
            "skipped_low_confidence": 0, "already_cached": 0,
        }

    monkeypatch.setattr(main_module, "annotate_unresolved_nodes", fake_annotate)  # type: ignore[union-attr]
    resp = client.post("/annotate")
    assert resp.status_code == 200
    assert resp.json()["annotated"] == 0

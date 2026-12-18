"""M7 tests — watchlists, webhook fan-out, dedup, and diff freshness stamping."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import notify
from app.models import Diff, Network, StateContent, WebhookDelivery


def _orange(*, changed: bool = False, extra: dict | None = None) -> dict:
    solde = "Solde: <AMT> (maj)" if changed else "Solde: <AMT>"
    nodes = [
        {"path": "*144#", "state_hash": "h_root", "kind": "MENU", "redacted_text": "Orange"},
        {"path": "*144#>1", "state_hash": "h_solde", "kind": "INFO_LEAF", "redacted_text": solde},
    ]
    edges = [{"from_path": "*144#", "input": "1", "to_state_hash": "h_solde"}]
    if extra:
        nodes.append(extra)
        edges.append(
            {"from_path": "*144#", "input": extra["path"].split(">")[-1],
             "to_state_hash": extra["state_hash"]}
        )
    return {"operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
            "nodes": nodes, "edges": edges}


def test_watchlist_crud(client: TestClient, db_session: Session) -> None:
    client.post("/crawls", json=_orange())
    net_id = db_session.query(Network).one().id
    w = client.post(
        "/watchlists",
        json={"network_id": net_id, "label": "depot", "path_prefix": "*144#>1", "email": "a@b.co"},
    ).json()
    assert w["path_prefix"] == "*144#>1"
    listed = client.get("/watchlists", params={"network_id": net_id}).json()
    assert len(listed) == 1
    client.delete(f"/watchlists/{w['id']}")
    assert client.get("/watchlists", params={"network_id": net_id}).json()[0]["active"] is False


def test_watchlist_requires_a_channel(client: TestClient, db_session: Session) -> None:
    client.post("/crawls", json=_orange())
    net_id = db_session.query(Network).one().id
    resp = client.post("/watchlists", json={"network_id": net_id, "path_prefix": ""})
    assert resp.status_code == 400


def test_matching_watchlist_gets_a_delivery(client: TestClient, db_session: Session) -> None:
    """A change under a watched prefix creates a delivery row (webhook target unreachable in the
    test, so it lands 'failed' — but the outbox row proves the fan-out fired for the right one)."""
    a = client.post("/crawls", json=_orange()).json()
    net_id = a["network_id"]
    client.post(
        "/watchlists",
        json={"network_id": net_id, "path_prefix": "*144#>1",
              "webhook_url": "http://127.0.0.1:1/hook"},
    )
    client.post(
        "/watchlists",  # a non-matching watchlist on a different branch
        json={"network_id": net_id, "path_prefix": "*144#>9",
              "webhook_url": "http://127.0.0.1:1/hook"},
    )
    client.post("/crawls", json=_orange(changed=True))
    client.post(f"/networks/{net_id}/diff")

    diff = db_session.query(Diff).order_by(Diff.id.desc()).first()
    fired = notify.fan_out_diff(db_session, diff)
    assert fired == 1  # only the matching watchlist
    deliveries = db_session.query(WebhookDelivery).all()
    assert len(deliveries) == 1
    assert deliveries[0].status == "failed"  # unreachable endpoint, recorded not raised


def test_fan_out_is_deduped_per_diff(client: TestClient, db_session: Session) -> None:
    a = client.post("/crawls", json=_orange()).json()
    net_id = a["network_id"]
    client.post("/watchlists", json={"network_id": net_id, "path_prefix": "",
                                     "webhook_url": "http://127.0.0.1:1/hook"})
    client.post("/crawls", json=_orange(changed=True))
    client.post(f"/networks/{net_id}/diff")
    diff = db_session.query(Diff).order_by(Diff.id.desc()).first()

    assert notify.fan_out_diff(db_session, diff) == 1
    assert notify.fan_out_diff(db_session, diff) == 0  # second call fires nothing new
    assert db_session.query(WebhookDelivery).count() == 1


def test_diff_carries_a_summary(client: TestClient, db_session: Session) -> None:
    a = client.post("/crawls", json=_orange()).json()
    net_id = a["network_id"]
    promo = {"path": "*144#>2", "state_hash": "h_promo", "kind": "INFO_LEAF",
             "redacted_text": "Nouveau forfait 500F"}
    client.post("/crawls", json=_orange(extra=promo))
    diff = client.post(f"/networks/{net_id}/diff").json()
    # No ANTHROPIC_API_KEY in tests -> deterministic French fallback summary.
    assert diff["summary"]
    assert "ajout" in diff["summary"].lower()


def test_ingest_stamps_freshness(client: TestClient, db_session: Session) -> None:
    client.post("/crawls", json=_orange())
    before = db_session.query(StateContent).all()
    assert all(sc.last_verified_at is not None for sc in before)
    old = datetime.now(UTC) - timedelta(days=2)
    for sc in before:
        sc.last_verified_at = old
    db_session.commit()

    # Re-observing the same content on a later crawl refreshes last_verified_at.
    client.post("/crawls", json=_orange())
    db_session.expire_all()
    refreshed = db_session.query(StateContent).all()
    assert all(sc.last_verified_at > old for sc in refreshed)


def test_patch_crawl_does_not_falsely_refresh_untouched_content(
    client: TestClient, db_session: Session
) -> None:
    """Regression: a patch crawl re-dials only its seed paths — it must NOT stamp copied-forward
    content as verified-now, or the freshness SLA would lie about paths we never dialed."""
    client.post("/crawls", json=_orange())
    # Age both content rows to 2 days ago.
    old = datetime.now(UTC) - timedelta(days=2)
    for sc in db_session.query(StateContent).all():
        sc.last_verified_at = old
    db_session.commit()
    solde = db_session.query(StateContent).filter_by(state_hash="h_solde").one()
    solde_id = solde.id

    # A patch that only re-dials the ROOT (not the solde leaf). The backend copies the solde node
    # forward; its content must keep the stale timestamp — we didn't verify it tonight.
    client.post(
        "/crawls",
        json={
            "operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
            "is_patch": True,
            "nodes": [
                {"path": "*144#", "state_hash": "h_root", "kind": "MENU", "redacted_text": "Orange"}
            ],
            "edges": [{"from_path": "*144#", "input": "1", "to_state_hash": "h_solde"}],
        },
    )
    db_session.expire_all()
    root = db_session.query(StateContent).filter_by(state_hash="h_root").one()
    solde_after = db_session.get(StateContent, solde_id)
    assert root.last_verified_at > old       # the re-dialed root got refreshed
    assert solde_after.last_verified_at == old  # the copied-forward leaf did NOT

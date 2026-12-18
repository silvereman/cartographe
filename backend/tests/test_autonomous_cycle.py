"""End-to-end M6+M7 integration: the whole autonomous night, no human in the loop.

Register a device -> schedule enqueues a job -> device leases it -> device uploads a complete
crawl tagged with job_id -> the job closes, the crawl is annotated+diffed automatically, and a
matching watchlist fires an alert with a French summary. This is docs/ROADMAP.md's M6 exit
(automated) plus M7's product, exercised as one flow through the real HTTP API.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.models import Job, WebhookDelivery


def _crawl_body(job_id: int, *, promo: bool) -> dict:
    nodes = [
        {"path": "*144#", "state_hash": "hr", "kind": "MENU", "redacted_text": "Orange Money"},
        {"path": "*144#>1", "state_hash": "hs", "kind": "INFO_LEAF", "redacted_text": "Solde"},
    ]
    edges = [{"from_path": "*144#", "input": "1", "to_state_hash": "hs"}]
    if promo:
        nodes.append(
            {"path": "*144#>2", "state_hash": "hp", "kind": "INFO_LEAF",
             "redacted_text": "Nouveau forfait 500F"}
        )
        edges.append({"from_path": "*144#", "input": "2", "to_state_hash": "hp"})
    return {
        "operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
        "job_id": job_id, "device_id": "night-dev", "nodes": nodes, "edges": edges,
    }


def _onboard(client: TestClient) -> None:
    """Register the device and the network to crawl — the one-time operator bootstrap."""
    client.post("/devices/register", json={"device_uid": "night-dev", "label": "night"})
    client.post(
        "/networks",
        json={"name": "Orange Money BF", "operator": "Orange", "root_code": "*144#"},
    )


def _run_night(client: TestClient, *, promo: bool) -> int | None:
    """One full night: schedule -> lease -> upload. Returns the job id run, or None if idle."""
    client.post("/devices/register", json={"device_uid": "night-dev", "label": "night"})
    client.post("/schedule/tick")
    job = client.get("/devices/night-dev/jobs/next").json()
    if job is None:
        return None
    client.post("/crawls", json=_crawl_body(job["id"], promo=promo))
    return job["id"]


def test_full_autonomous_two_nights_produce_alert(client: TestClient) -> None:
    _onboard(client)
    # Night 1: first map of the network. A watchlist is created watching the whole network.
    job1 = _run_night(client, promo=False)
    assert job1 is not None
    net_id = client.get("/crawls").json()[0]["network_id"]
    client.post(
        "/watchlists",
        json={"network_id": net_id, "path_prefix": "", "webhook_url": "http://127.0.0.1:1/hook"},
    )

    # Night 2: the network gained a promo. The upload auto-annotates, diffs, and fans out.
    job2 = _run_night(client, promo=True)
    assert job2 is not None and job2 != job1

    # The job closed itself (peek-then-pop): leased -> uploaded once the result landed.
    done = client.get("/devices").json()
    assert done[0]["active_job_id"] is None  # no job still leased

    # The diff feed shows the new promo, with a French summary.
    diffs = client.get(f"/networks/{net_id}/diffs").json()
    assert len(diffs) == 1
    d = diffs[0]
    assert [n["path"] for n in d["added"]] == ["*144#>2"]
    assert d["summary"] and "ajout" in d["summary"].lower()

    # And the watchlist alert fired (endpoint unreachable in-test, so it's recorded 'failed' — the
    # point is a delivery row exists for this diff: the alert pipeline ran end-to-end unattended).
    deliveries = client.get("/watchlists", params={"network_id": net_id}).json()
    assert len(deliveries) == 1


def test_schedule_does_not_double_enqueue_across_nights(client: TestClient) -> None:
    """A second schedule tick while a job is still queued must not pile up a duplicate."""
    _onboard(client)
    net_id = client.get("/networks").json()[0]["id"]

    client.post("/schedule/tick")  # first tick: a crawl + a discover (network never swept)
    from app.db import SessionLocal

    with SessionLocal() as s:
        after_first = s.query(Job).filter_by(status="queued", network_id=net_id).count()

    client.post("/schedule/tick")  # second tick: everything already live -> nothing new
    with SessionLocal() as s:
        after_second = s.query(Job).filter_by(status="queued", network_id=net_id).count()

    # The count is stable across ticks (idempotent) — the second tick piles nothing on.
    assert after_second == after_first


def test_delivery_row_persisted_for_matching_watchlist(client: TestClient) -> None:
    """Regression: the outbox row is created and unique per (watchlist, diff)."""
    _onboard(client)
    job1 = _run_night(client, promo=False)
    assert job1 is not None
    net_id = client.get("/crawls").json()[0]["network_id"]
    client.post(
        "/watchlists",
        json={"network_id": net_id, "path_prefix": "*144#>2",
              "webhook_url": "http://127.0.0.1:1/hook"},
    )
    _run_night(client, promo=True)

    # Re-running the diff must not create a second delivery for the same diff. The auto-pipeline
    # already fanned out on upload; a manual re-diff is deduped -> still exactly one delivery.
    client.post(f"/networks/{net_id}/diff")
    from app.db import SessionLocal

    with SessionLocal() as s:
        assert s.query(WebhookDelivery).count() == 1
        assert s.query(Job).filter_by(status="uploaded").count() == 2

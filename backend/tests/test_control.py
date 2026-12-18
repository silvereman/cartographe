"""M6 control-plane tests — the load-bearing guarantees of the device fleet (docs/ROADMAP.md M6).

Focus: lease semantics = peek-then-pop at fleet level (a dead lease re-issues, work is never
silently dropped), server-side full-vs-patch decision, job<->crawl linkage, and the kill switch.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import control
from app.models import Crawl, Device, Job, Network


def _register(client: TestClient, uid: str = "dev-1") -> dict:
    return client.post(
        "/devices/register",
        json={"device_uid": uid, "label": "test", "battery_pct": 90, "charging": True},
    ).json()


def _seed_network(db: Session, name: str = "Orange Money BF") -> Network:
    net = Network(name=name, operator="Orange", root_code="*144#", country="BF")
    db.add(net)
    db.flush()
    # Mirror production: every network owns a canonical EntryPoint for its primary root (created by
    # POST /networks or the startup backfill). Marking it swept keeps discovery from being "due" so
    # these full/patch scheduler tests see only the crawl job, not an extra discover job.
    from datetime import UTC, datetime

    from app.models import EntryPoint

    db.add(
        EntryPoint(
            network_id=net.id,
            code=net.root_code,
            alias_of=None,
            is_deep_crawled=True,
            discovered_state_hash="seed",  # non-null = "has been swept"
            last_verified_at=datetime.now(UTC),
        )
    )
    db.commit()
    return net


def test_register_is_idempotent_upsert(client: TestClient, db_session: Session) -> None:
    _register(client, "dev-x")
    _register(client, "dev-x")
    assert db_session.query(Device).filter_by(device_uid="dev-x").count() == 1


def test_lease_hands_out_queued_job_once(client: TestClient, db_session: Session) -> None:
    net = _seed_network(db_session)
    db_session.add(Job(network_id=net.id, kind="full", config={"rootCode": "*144#"}))
    db_session.commit()
    _register(client, "dev-1")

    first = client.get("/devices/dev-1/jobs/next").json()
    assert first is not None
    assert first["network_id"] == net.id
    # Second poll: nothing left to lease.
    assert client.get("/devices/dev-1/jobs/next").json() is None


def test_paused_device_is_never_leased(client: TestClient, db_session: Session) -> None:
    net = _seed_network(db_session)
    db_session.add(Job(network_id=net.id, kind="full", config={}))
    db_session.commit()
    _register(client, "dev-1")
    client.post("/devices/dev-1/pause", params={"paused": True})

    assert client.get("/devices/dev-1/jobs/next").json() is None
    # Un-pausing releases the job again.
    client.post("/devices/dev-1/pause", params={"paused": False})
    assert client.get("/devices/dev-1/jobs/next").json() is not None


def test_expired_lease_is_reissued(client: TestClient, db_session: Session) -> None:
    """The peek-then-pop guarantee at fleet level: a device that leased a job and died must NOT
    silently drop the work — once its lease expires the job is re-issuable."""
    net = _seed_network(db_session)
    job = Job(network_id=net.id, kind="full", config={})
    db_session.add(job)
    db_session.commit()
    _register(client, "dead-dev")

    leased = client.get("/devices/dead-dev/jobs/next").json()
    assert leased is not None

    # Simulate the device dying: force the lease into the past.
    db_session.get(Job, leased["id"]).lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db_session.commit()

    _register(client, "healthy-dev")
    reissued = client.get("/devices/healthy-dev/jobs/next").json()
    assert reissued is not None
    assert reissued["id"] == leased["id"]  # same work, re-handed to a live device


def test_completed_job_marked_uploaded_on_crawl(client: TestClient, db_session: Session) -> None:
    """The job leaves the queue only when its result is ingested (peek-then-pop)."""
    net = _seed_network(db_session)
    job = Job(network_id=net.id, kind="full", config={})
    db_session.add(job)
    db_session.commit()
    job_id = job.id
    _register(client, "dev-1")
    client.get("/devices/dev-1/jobs/next")

    client.post(
        "/crawls",
        json={
            "operator": "Orange",
            "network_name": "Orange Money BF",
            "root_code": "*144#",
            "job_id": job_id,
            "device_id": "dev-1",
            "nodes": [
                {"path": "*144#", "state_hash": "h", "kind": "INFO_LEAF", "redacted_text": "ok"}
            ],
            "edges": [],
        },
    )
    db_session.expire_all()
    done = db_session.get(Job, job_id)
    assert done.status == "uploaded"
    assert done.crawl_id is not None


def test_heartbeat_renews_the_lease(client: TestClient, db_session: Session) -> None:
    """Regression: a live heartbeat must push lease_expires_at forward so a long crawl isn't
    reclaimed and re-issued mid-run. LEASE_TTL is a silence timeout, not a crawl-duration cap."""
    net = _seed_network(db_session)
    job = Job(network_id=net.id, kind="full", config={})
    db_session.add(job)
    db_session.commit()
    job_id = job.id
    _register(client, "dev-1")
    client.get("/devices/dev-1/jobs/next")  # leased; lease_expires_at set

    # Simulate a crawl that has run most of its lease: push the expiry to just ahead of now.
    leased = db_session.get(Job, job_id)
    near = datetime.now(UTC) + timedelta(seconds=30)
    leased.lease_expires_at = near
    db_session.commit()

    client.post("/devices/dev-1/heartbeat", json={"job_id": job_id, "nodes_done": 50})
    db_session.expire_all()
    after = db_session.get(Job, job_id)
    assert after.status == "running"
    assert after.lease_expires_at > near  # renewed well past the near-expiry


def test_cancel_flag_returned_on_heartbeat(client: TestClient, db_session: Session) -> None:
    net = _seed_network(db_session)
    job = Job(network_id=net.id, kind="full", config={}, status="leased")
    db_session.add(job)
    db_session.commit()
    job_id = job.id
    _register(client, "dev-1")

    hb = client.post(
        "/devices/dev-1/heartbeat", json={"job_id": job_id, "nodes_done": 3, "frontier_left": 2}
    ).json()
    assert hb["cancelled"] is False

    client.post(f"/jobs/{job_id}/cancel")
    hb2 = client.post("/devices/dev-1/heartbeat", json={"job_id": job_id}).json()
    assert hb2["cancelled"] is True


def test_scheduler_first_run_is_full(client: TestClient, db_session: Session) -> None:
    _seed_network(db_session)
    _register(client, "dev-1")
    out = client.post("/schedule/tick").json()
    assert out["enqueued"] == 1
    job = db_session.query(Job).one()
    assert job.kind == "full"
    assert job.config["rootCode"] == "*144#"


def test_scheduler_skips_network_with_live_job(client: TestClient, db_session: Session) -> None:
    net = _seed_network(db_session)
    # A live crawl already covers this network's only deep root -> don't enqueue a duplicate.
    db_session.add(
        Job(network_id=net.id, kind="full", config={"rootCode": "*144#"}, status="queued")
    )
    db_session.commit()
    _register(client, "dev-1")
    out = client.post("/schedule/tick").json()
    assert out["enqueued"] == 0  # don't pile up a second job on a root already working


def test_scheduler_clean_complete_tree_reverifies_with_full(
    client: TestClient, db_session: Session
) -> None:
    """A clean complete tree (no unresolved paths) -> a light re-verification full walk."""
    _seed_network(db_session)
    _register(client, "dev-1")
    client.post(
        "/crawls",
        json={
            "operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
            "nodes": [
                {"path": "*144#", "state_hash": "hr", "kind": "MENU", "redacted_text": "menu"},
                {"path": "*144#>1", "state_hash": "hl", "kind": "INFO_LEAF", "redacted_text": "x"},
            ],
            "edges": [{"from_path": "*144#", "input": "1", "to_state_hash": "hl"}],
        },
    )
    net_obj = db_session.query(Network).one()
    assert db_session.query(Crawl).order_by(Crawl.id.desc()).first().status == "complete"
    kind, _ = control.decide_kind_and_config(db_session, net_obj, db_session.query(Device).first())
    assert kind == "full"


def test_scheduler_patches_after_complete_with_unresolved(
    client: TestClient, db_session: Session
) -> None:
    """A complete crawl that still carries an UNKNOWN path -> next job is a patch seeded with it."""
    net = _seed_network(db_session)
    _register(client, "dev-1")
    client.post(
        "/crawls",
        json={
            "operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
            "nodes": [
                {"path": "*144#", "state_hash": "hr", "kind": "MENU", "redacted_text": "menu"},
                {"path": "*144#>1", "state_hash": "hl", "kind": "INFO_LEAF", "redacted_text": "x"},
                {"path": "*144#>2", "state_hash": "hu", "kind": "UNKNOWN", "redacted_text": "?"},
            ],
            "edges": [
                {"from_path": "*144#", "input": "1", "to_state_hash": "hl"},
                {"from_path": "*144#", "input": "2", "to_state_hash": "hu"},
            ],
        },
    )
    # An UNKNOWN node makes the crawl 'partial'. Force it complete to isolate the patch-decision
    # branch: decide_kind_and_config keys on the LAST COMPLETE crawl's unresolved paths.
    latest = db_session.query(Crawl).order_by(Crawl.id.desc()).first()
    latest.status = "complete"
    db_session.commit()

    net_obj = db_session.get(Network, net.id)
    kind, config = control.decide_kind_and_config(
        db_session, net_obj, db_session.query(Device).first()
    )
    assert kind == "patch"
    assert config["seedPaths"] == ["*144#>2"]


def test_fleet_health_reports_device(client: TestClient, db_session: Session) -> None:
    _register(client, "dev-1")
    fleet = client.get("/devices").json()
    assert len(fleet) == 1
    row = fleet[0]
    assert row["device_uid"] == "dev-1"
    assert row["battery_pct"] == 90
    assert row["seconds_since_seen"] is not None

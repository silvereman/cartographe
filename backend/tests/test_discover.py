"""Phase 3 — entry-point discovery ingest + autonomous scheduling (docs/ENTRYPOINT_DISCOVERY.md).

Covers: /discover reconciles a swept root set into EntryPoint rows with alias grouping; a newly
appeared root becomes a feed signal; re-running the same sweep is idempotent (no duplicate diff);
and the scheduler enqueues a weekly discover plus a nightly crawl per deep-crawlable root.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.control import DISCOVERY_INTERVAL
from app.models import EntryPoint, Job


def _onboard(client, root="*555#", operator="Moov"):
    return client.post(
        "/networks",
        json={"name": f"{operator} BF", "operator": operator, "root_code": root},
    ).json()


def _sweep(client, root="*555#", operator="Moov", roots=None):
    return client.post(
        "/discover",
        json={
            "operator": operator,
            "network_name": f"{operator} BF",
            "root_code": root,
            "roots": roots or [],
        },
    )


def test_discover_records_canonical_roots_and_aliases(client):
    _onboard(client)
    r = _sweep(
        client,
        roots=[
            {"code": "*555#", "state_hash": "menuA"},
            {"code": "*128#", "state_hash": "menuB"},
            {"code": "*200#", "state_hash": "menuA", "alias_of_code": "*555#"},  # *555#'s menu
        ],
    )
    assert r.status_code == 200
    body = r.json()
    assert body["canonical_count"] == 2   # *555# and *128#
    assert body["alias_count"] == 1       # *200# aliases *555#

    net = client.get("/networks").json()[0]
    eps = {ep["code"]: ep for ep in net["entry_points"]}
    assert eps["*200#"]["is_alias"] is True
    assert eps["*200#"]["alias_of_code"] == "*555#"
    assert eps["*200#"]["is_deep_crawled"] is False   # aliases aren't deep-crawled
    assert eps["*128#"]["is_deep_crawled"] is True


def test_new_root_becomes_a_feed_signal(client):
    net = _onboard(client)   # backfill gives it a canonical *555# already
    # First sweep confirms *555# (already known) and finds *128# NEW.
    _sweep(
        client,
        roots=[
            {"code": "*555#", "state_hash": "menuA"},
            {"code": "*128#", "state_hash": "menuB"},
        ],
    )
    diffs = client.get(f"/networks/{net['id']}/entry-point-diffs").json()
    assert len(diffs) == 1
    added_codes = [a["code"] for a in diffs[0]["added"]]
    assert added_codes == ["*128#"]   # *555# was already known (backfilled), not "new"
    assert "*128#" in diffs[0]["summary"]
    assert "Moov" in diffs[0]["summary"]


def test_resweep_is_idempotent_no_duplicate_diff(client):
    net = _onboard(client)
    roots = [{"code": "*555#", "state_hash": "menuA"}, {"code": "*128#", "state_hash": "menuB"}]
    _sweep(client, roots=roots)
    _sweep(client, roots=roots)   # identical second sweep
    diffs = client.get(f"/networks/{net['id']}/entry-point-diffs").json()
    assert len(diffs) == 1   # only the first sweep's new-root signal; the re-sweep added nothing

    # And no duplicate EntryPoint rows.
    assert len(client.get("/networks").json()[0]["entry_points"]) == 2


def test_discover_rejects_empty_root_set(client):
    _onboard(client)
    r = _sweep(client, roots=[])
    assert r.status_code == 400


def test_scheduler_enqueues_discover_and_per_root_crawls(client, db_session):
    # A network with two deep-crawlable roots, freshly swept (so no discover is due yet).
    client.post("/devices/register", json={"device_uid": "dev", "label": "d"})
    net = _onboard(client)
    _sweep(
        client,
        roots=[{"code": "*555#", "state_hash": "a"}, {"code": "*128#", "state_hash": "b"}],
    )
    client.post("/schedule/tick")

    jobs = db_session.query(Job).filter(Job.network_id == net["id"]).all()
    crawl_roots = {j.config["rootCode"] for j in jobs if j.kind in ("full", "patch")}
    assert crawl_roots == {"*555#", "*128#"}   # a crawl job per deep root, not just the primary
    # Just swept -> no discover job this tick.
    assert not any(j.kind == "discover" for j in jobs)


def test_scheduler_enqueues_discover_when_due(client, db_session):
    client.post("/devices/register", json={"device_uid": "dev", "label": "d"})
    net = _onboard(client)
    # Sweep, then backdate the sweep marker past the interval so a re-sweep is due.
    _sweep(client, roots=[{"code": "*555#", "state_hash": "a"}])
    stale = datetime.now(UTC) - DISCOVERY_INTERVAL - timedelta(days=1)
    for ep in db_session.query(EntryPoint).filter(EntryPoint.network_id == net["id"]).all():
        ep.last_verified_at = stale
    db_session.commit()

    client.post("/schedule/tick")
    kinds = {j.kind for j in db_session.query(Job).filter(Job.network_id == net["id"]).all()}
    assert "discover" in kinds


def test_never_swept_network_is_due_for_discovery(client, db_session):
    # A network onboarded but never swept (only its backfilled primary root) should be swept.
    client.post("/devices/register", json={"device_uid": "dev", "label": "d"})
    net = _onboard(client)
    client.post("/schedule/tick")
    kinds = {j.kind for j in db_session.query(Job).filter(Job.network_id == net["id"]).all()}
    assert "discover" in kinds


def test_patch_seed_paths_scoped_to_the_crawled_root(client, db_session):
    # Regression: with a multi-root network, a patch job for root B must NOT be seeded with root A's
    # unresolved paths. decide_kind_and_config filters seeds to those under the given root.
    from app.control import decide_kind_and_config
    from app.models import Crawl, Device, Network, Node, StateContent

    net = Network(name="Moov", operator="Moov", root_code="*555#", country="BF")
    db_session.add(net)
    db_session.flush()
    crawl = Crawl(network_id=net.id, status="complete")
    db_session.add(crawl)
    db_session.flush()
    # Two unresolved paths, one under each root.
    sc = StateContent(
        state_hash="h", screen_text=None, kind="UNKNOWN", first_seen_crawl_id=crawl.id
    )
    db_session.add(sc)
    db_session.flush()
    for p in ("*555#>1", "*128#>2"):
        db_session.add(Node(crawl_id=crawl.id, network_id=net.id, path=p, state_content_id=sc.id))
    db_session.commit()

    dev = Device(device_uid="d")
    db_session.add(dev)
    db_session.commit()

    kind, cfg = decide_kind_and_config(db_session, net, dev, "*128#")
    assert kind == "patch"
    assert cfg["seedPaths"] == ["*128#>2"]  # only THIS root's unresolved path, not *555#>1


def test_discover_job_closes_on_upload(client, db_session):
    client.post("/devices/register", json={"device_uid": "dev", "label": "d"})
    net = _onboard(client)
    # Manually queue a discover job, lease it, then upload a sweep tagged with its id.
    job = Job(network_id=net["id"], kind="discover", config={"rootCode": "*555#"}, status="leased")
    db_session.add(job)
    db_session.commit()
    job_id = job.id

    client.post(
        "/discover",
        json={
            "operator": "Moov", "network_name": "Moov BF", "root_code": "*555#",
            "job_id": job_id, "roots": [{"code": "*555#", "state_hash": "a"}],
        },
    )
    db_session.expire_all()
    assert db_session.get(Job, job_id).status == "uploaded"

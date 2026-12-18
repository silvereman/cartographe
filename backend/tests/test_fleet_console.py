"""Fleet console endpoints: GET /jobs (job board) + POST /networks/{id}/enqueue (on-demand)."""

from __future__ import annotations


def _onboard(client, operator="Moov", root="*555#"):
    return client.post(
        "/networks", json={"name": f"{operator} BF", "operator": operator, "root_code": root}
    ).json()


def test_enqueue_discover_queues_a_discover_job(client):
    net = _onboard(client)
    r = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "discover"})
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "discover"
    assert body["status"] == "queued"
    assert body["network_label"] == "Moov · *555#"


def test_enqueue_full_queues_a_full_crawl(client):
    net = _onboard(client)
    r = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "full"})
    assert r.status_code == 200
    assert r.json()["kind"] == "full"
    assert r.json()["root_code"] == "*555#"


def test_enqueue_is_deduped_per_kind(client):
    net = _onboard(client)
    a = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "discover"}).json()
    b = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "discover"}).json()
    assert a["id"] == b["id"]  # same live discover job, not a duplicate


def test_enqueue_unknown_network_404(client):
    r = client.post("/networks/999/enqueue", json={"kind": "full"})
    assert r.status_code == 404


def test_enqueue_bad_kind_400(client):
    net = _onboard(client)
    r = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "nonsense"})
    assert r.status_code == 400


def test_jobs_board_lists_queued_jobs_newest_first(client):
    net = _onboard(client)
    client.post(f"/networks/{net['id']}/enqueue", json={"kind": "full"})
    client.post(f"/networks/{net['id']}/enqueue", json={"kind": "discover"})
    jobs = client.get("/jobs").json()
    assert len(jobs) == 2
    assert jobs[0]["id"] > jobs[1]["id"]  # newest first
    kinds = {j["kind"] for j in jobs}
    assert kinds == {"full", "discover"}
    assert all(j["network_label"] == "Moov · *555#" for j in jobs)


def test_jobs_board_empty_when_no_jobs(client):
    assert client.get("/jobs").json() == []


def _add_entry_point(client, db_session, network_id, code):
    from app.models import EntryPoint
    db_session.add(
        EntryPoint(network_id=network_id, code=code, alias_of=None, is_deep_crawled=True)
    )
    db_session.commit()


def test_enqueue_specific_root(client, db_session):
    net = _onboard(client)  # primary *555#
    _add_entry_point(client, db_session, net["id"], "*128#")
    r = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "full", "root_code": "*128#"})
    assert r.status_code == 200
    assert r.json()["root_code"] == "*128#"  # crawls the CHOSEN root, not the primary


def test_enqueue_per_root_dedup_allows_other_roots(client, db_session):
    net = _onboard(client)
    _add_entry_point(client, db_session, net["id"], "*128#")
    def enq(root):
        return client.post(
            f"/networks/{net['id']}/enqueue", json={"kind": "full", "root_code": root}
        ).json()
    a = enq("*555#")
    b = enq("*555#")
    c = enq("*128#")
    assert a["id"] == b["id"]      # same root -> deduped
    assert c["id"] != a["id"]      # a different root -> its own job


def test_enqueue_rejects_root_not_on_network(client):
    net = _onboard(client)
    r = client.post(f"/networks/{net['id']}/enqueue", json={"kind": "full", "root_code": "*999#"})
    assert r.status_code == 400

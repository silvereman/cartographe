"""Diff engine tests (M5) — docs/DESIGN.md §10."""

from fastapi.testclient import TestClient


def _orange_crawl(*, extra_node: dict | None = None, changed_solde: bool = False) -> dict:
    """A 2-node Orange map: root menu -> solde leaf. Both nodes wired so the crawl is
    `complete` (root has an outgoing edge, solde is terminal)."""
    solde_text = "Solde: <AMT> (updated)" if changed_solde else "Solde: <AMT>"
    nodes = [
        {"path": "*144#", "state_hash": "h_root", "kind": "MENU", "redacted_text": "Orange Money"},
        {
            "path": "*144#>1",
            "state_hash": "h_solde",
            "kind": "INFO_LEAF",
            "redacted_text": solde_text,
        },
    ]
    edges = [{"from_path": "*144#", "input": "1", "to_state_hash": "h_solde"}]
    if extra_node:
        nodes.append(extra_node)
        edges.append(
            {
                "from_path": "*144#",
                "input": extra_node["path"].split(">")[-1],
                "to_state_hash": extra_node["state_hash"],
            }
        )
    return {
        "operator": "Orange",
        "network_name": "Orange Money BF",
        "root_code": "*144#",
        "nodes": nodes,
        "edges": edges,
    }


def test_diff_detects_added_node(client: TestClient) -> None:
    a = client.post("/crawls", json=_orange_crawl()).json()
    assert a["status"] == "complete"
    network_id = a["network_id"]

    new_promo = {
        "path": "*144#>2",
        "state_hash": "h_promo",
        "kind": "INFO_LEAF",
        "redacted_text": "Nouveau forfait 1Go a 500F",
    }
    b = client.post("/crawls", json=_orange_crawl(extra_node=new_promo)).json()
    assert b["status"] == "complete"

    resp = client.post(f"/networks/{network_id}/diff")
    assert resp.status_code == 200
    diff = resp.json()
    assert diff["crawl_a"] == a["id"]
    assert diff["crawl_b"] == b["id"]
    assert [n["path"] for n in diff["added"]] == ["*144#>2"]
    assert diff["removed"] == []
    assert diff["changed"] == []


def test_diff_detects_removed_node(client: TestClient) -> None:
    extra = {
        "path": "*144#>2",
        "state_hash": "h_promo",
        "kind": "INFO_LEAF",
        "redacted_text": "Forfait ete",
    }
    a = client.post("/crawls", json=_orange_crawl(extra_node=extra)).json()
    client.post("/crawls", json=_orange_crawl()).json()  # promo gone

    diff = client.post(f"/networks/{a['network_id']}/diff").json()
    assert [n["path"] for n in diff["removed"]] == ["*144#>2"]
    assert diff["added"] == []


def test_diff_detects_changed_node(client: TestClient) -> None:
    a = client.post("/crawls", json=_orange_crawl()).json()
    client.post("/crawls", json=_orange_crawl(changed_solde=True)).json()

    diff = client.post(f"/networks/{a['network_id']}/diff").json()
    assert diff["added"] == []
    assert diff["removed"] == []
    assert len(diff["changed"]) == 1
    changed = diff["changed"][0]
    assert changed["path"] == "*144#>1"
    assert changed["before"]["screen_text"] == "Solde: <AMT>"
    assert changed["after"]["screen_text"] == "Solde: <AMT> (updated)"


def test_diff_returns_null_with_no_prior_complete_crawl(client: TestClient) -> None:
    a = client.post("/crawls", json=_orange_crawl()).json()
    resp = client.post(f"/networks/{a['network_id']}/diff")
    assert resp.status_code == 200
    assert resp.json() is None


def test_diff_skips_partial_crawls_as_baseline(client: TestClient) -> None:
    a = client.post("/crawls", json=_orange_crawl()).json()

    partial = _orange_crawl()
    partial["nodes"].append(
        {"path": "*144#>3", "state_hash": "h_unknown", "kind": "PENDING_AI", "redacted_text": "???"}
    )
    partial["edges"].append({"from_path": "*144#", "input": "3", "to_state_hash": "h_unknown"})
    b = client.post("/crawls", json=partial).json()
    assert b["status"] == "partial"

    # Only a complete crawl exists as a candidate baseline; b is partial so there's no
    # second complete snapshot yet -> no diff to compute.
    resp = client.post(f"/networks/{a['network_id']}/diff")
    assert resp.json() is None


def test_diff_404_for_missing_network(client: TestClient) -> None:
    assert client.post("/networks/999/diff").status_code == 404
    assert client.get("/networks/999/diffs").status_code == 404


def test_diffs_feed_lists_newest_first(client: TestClient) -> None:
    a = client.post("/crawls", json=_orange_crawl()).json()
    network_id = a["network_id"]
    b = client.post("/crawls", json=_orange_crawl(changed_solde=True)).json()
    client.post(f"/networks/{network_id}/diff")

    extra = {
        "path": "*144#>2",
        "state_hash": "h_promo",
        "kind": "INFO_LEAF",
        "redacted_text": "Nouveau",
    }
    c = client.post("/crawls", json=_orange_crawl(changed_solde=True, extra_node=extra)).json()
    client.post(f"/networks/{network_id}/diff")

    feed = client.get(f"/networks/{network_id}/diffs").json()
    assert len(feed) == 2
    assert feed[0]["crawl_a"] == b["id"]
    assert feed[0]["crawl_b"] == c["id"]
    assert feed[1]["crawl_a"] == a["id"]
    assert feed[1]["crawl_b"] == b["id"]

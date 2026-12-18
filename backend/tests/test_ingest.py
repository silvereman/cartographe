"""Ingest endpoint + status computation tests."""

from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.models import Node, StateContent


def _moov_crawl() -> dict:
    """A small Moov-shaped crawl: root menu → solde leaf + transfer branch to a PIN gate."""
    return {
        "operator": "Moov",
        "network_name": "Moov Money BF",
        "root_code": "*128#",
        "nodes": [
            {
                "path": "*128#",
                "state_hash": "h_root",
                "kind": "MENU",
                "redacted_text": "MOOV Money",
            },
            {
                "path": "*128#>1",
                "state_hash": "h_solde",
                "kind": "INFO_LEAF",
                "redacted_text": "Solde: <AMT>",
            },
            {
                "path": "*128#>2",
                "state_hash": "h_phone",
                "kind": "PHONE_FIELD",
                "redacted_text": "Numero",
            },
            {
                "path": "*128#>2>70000000",
                "state_hash": "h_amt",
                "kind": "AMOUNT_FIELD",
                "redacted_text": "Montant",
            },
            {
                "path": "*128#>2>70000000>500",
                "state_hash": "h_pin",
                "kind": "PIN_GATE",
                "redacted_text": "Code secret",
            },
        ],
        "edges": [
            {"from_path": "*128#", "input": "1", "to_state_hash": "h_solde"},
            {"from_path": "*128#", "input": "2", "to_state_hash": "h_phone"},
            {"from_path": "*128#>2", "input": "70000000", "to_state_hash": "h_amt"},
            {"from_path": "*128#>2>70000000", "input": "500", "to_state_hash": "h_pin"},
        ],
        "heartbeats": [{"nodes_done": 5, "frontier_left": 0, "last_screen_kind": "PIN_GATE"}],
    }


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_ingest_persists_and_marks_complete(client: TestClient) -> None:
    resp = client.post("/crawls", json=_moov_crawl())
    assert resp.status_code == 200
    body = resp.json()
    assert body["node_count"] == 5
    assert body["edge_count"] == 4
    # Every non-terminal node has an outgoing edge and there are no PENDING_AI nodes → complete.
    assert body["status"] == "complete"


def test_ingest_marks_partial_when_pending_ai(client: TestClient) -> None:
    crawl = _moov_crawl()
    crawl["nodes"].append(
        {"path": "*128#>3", "state_hash": "h_unknown", "kind": "PENDING_AI", "redacted_text": "???"}
    )
    crawl["edges"].append({"from_path": "*128#", "input": "3", "to_state_hash": "h_unknown"})
    status = client.post("/crawls", json=crawl).json()["status"]
    assert status == "partial"


def test_tree_round_trips(client: TestClient) -> None:
    crawl_id = client.post("/crawls", json=_moov_crawl()).json()["id"]
    tree = client.get(f"/crawls/{crawl_id}/tree").json()
    assert tree["status"] == "complete"
    assert len(tree["nodes"]) == 5
    pin = next(n for n in tree["nodes"] if n["kind"] == "PIN_GATE")
    assert pin["is_terminal"] is True
    # The PIN value never appears in stored text (it is captured, never typed; redacted on device).
    assert "500" not in (pin["screen_text"] or "")


def test_same_network_reused_across_crawls(client: TestClient) -> None:
    a = client.post("/crawls", json=_moov_crawl()).json()
    b = client.post("/crawls", json=_moov_crawl()).json()
    assert a["network_id"] == b["network_id"]  # one network, two snapshots
    assert a["id"] != b["id"]

    # Content-addressed storage: the identical 5-node payload uploaded twice produces only
    # 5 StateContent rows (not 10) -- the second crawl's nodes reuse the first's content.
    # Node bridge rows are still 10 (5 per crawl), since each crawl needs its own pointers.
    session = SessionLocal()
    try:
        assert session.query(StateContent).count() == 5
        assert session.query(Node).count() == 10
    finally:
        session.close()


def test_cross_crawl_content_dedup(client: TestClient) -> None:
    # Two crawls, same (state_hash, screen_text) at different paths -> one StateContent row.
    crawl_a = {
        "operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
        "nodes": [{"path": "*144#", "state_hash": "h_x", "kind": "MENU", "redacted_text": "foo"}],
    }
    crawl_b = {
        "operator": "Orange", "network_name": "Orange Money BF", "root_code": "*144#",
        "nodes": [{"path": "*144#>1", "state_hash": "h_x", "kind": "MENU", "redacted_text": "foo"}],
    }
    client.post("/crawls", json=crawl_a)
    client.post("/crawls", json=crawl_b)

    session = SessionLocal()
    try:
        contents = session.query(StateContent).filter_by(state_hash="h_x").all()
        assert len(contents) == 1
        nodes = session.query(Node).filter_by(state_content_id=contents[0].id).all()
        assert len(nodes) == 2  # both crawls' bridge rows point at the same content
    finally:
        session.close()


def test_same_hash_different_text_creates_new_variant(client: TestClient) -> None:
    # The promo-price-change case: state_hash masks amounts, so the SAME hash can carry
    # DIFFERENT screen_text across crawls. Must create a new variant, never overwrite.
    crawl_a = {
        "operator": "Moov", "network_name": "Moov Money BF", "root_code": "*555#",
        "nodes": [{"path": "*555#>7", "state_hash": "h_y", "kind": "INFO_LEAF",
                   "redacted_text": "Forfait 1Go a 500F"}],
    }
    crawl_b = {
        "operator": "Moov", "network_name": "Moov Money BF", "root_code": "*555#",
        "nodes": [{"path": "*555#>7", "state_hash": "h_y", "kind": "INFO_LEAF",
                   "redacted_text": "Forfait 1Go a 600F"}],
    }
    id_a = client.post("/crawls", json=crawl_a).json()["id"]
    id_b = client.post("/crawls", json=crawl_b).json()["id"]

    session = SessionLocal()
    try:
        assert session.query(StateContent).filter_by(state_hash="h_y").count() == 2
    finally:
        session.close()

    tree_a = client.get(f"/crawls/{id_a}/tree").json()
    tree_b = client.get(f"/crawls/{id_b}/tree").json()
    # Find by path (the tree may also carry a synthesized *555# root parent — see the backfill).
    node_a = next(n for n in tree_a["nodes"] if n["path"] == "*555#>7")
    node_b = next(n for n in tree_b["nodes"] if n["path"] == "*555#>7")
    assert node_a["screen_text"] == "Forfait 1Go a 500F"
    assert node_b["screen_text"] == "Forfait 1Go a 600F"


def test_patch_ingest_copies_forward_unchanged_paths(client: TestClient) -> None:
    full_id = client.post("/crawls", json=_moov_crawl()).json()["id"]

    patch = {
        "operator": "Moov", "network_name": "Moov Money BF", "root_code": "*128#",
        "is_patch": True,
        "nodes": [
            {"path": "*128#>1", "state_hash": "h_solde", "kind": "INFO_LEAF",
             "redacted_text": "Solde: <AMT> (updated)"},
        ],
    }
    patch_resp = client.post("/crawls", json=patch)
    assert patch_resp.status_code == 200
    patch_id = patch_resp.json()["id"]
    assert patch_id != full_id

    tree = client.get(f"/crawls/{patch_id}/tree").json()
    assert len(tree["nodes"]) == 5  # all 5 paths present, not just the 1 uploaded

    by_path = {n["path"]: n for n in tree["nodes"]}
    assert by_path["*128#>1"]["screen_text"] == "Solde: <AMT> (updated)"  # the patched path
    assert by_path["*128#"]["screen_text"] == "MOOV Money"  # copied forward unchanged

    session = SessionLocal()
    try:
        copied = session.query(Node).filter_by(crawl_id=patch_id, path="*128#").one()
        original = session.query(Node).filter_by(crawl_id=full_id, path="*128#").one()
        assert copied.copied_forward is True
        assert copied.state_content_id == original.state_content_id  # same content, no dup row

        patched = session.query(Node).filter_by(crawl_id=patch_id, path="*128#>1").one()
        assert patched.copied_forward is False
    finally:
        session.close()


def test_patch_ingest_without_prior_crawl_is_rejected(client: TestClient) -> None:
    patch = {
        "operator": "Telecel", "network_name": "Telecel Money BF", "root_code": "*999#",
        "is_patch": True,
        "nodes": [{"path": "*999#", "state_hash": "h_new", "kind": "MENU", "redacted_text": "x"}],
    }
    resp = client.post("/crawls", json=patch)
    assert resp.status_code == 400


def test_unresolved_lists_unknown_and_pending_ai(client: TestClient) -> None:
    crawl = _moov_crawl()
    crawl["nodes"].append(
        {"path": "*128#>3", "state_hash": "h_unknown", "kind": "PENDING_AI", "redacted_text": "???"}
    )
    crawl_id = client.post("/crawls", json=crawl).json()["id"]
    unresolved = client.get(f"/crawls/{crawl_id}/unresolved").json()
    assert unresolved == ["h_unknown"]


def test_unresolved_404_for_missing_crawl(client: TestClient) -> None:
    assert client.get("/crawls/999/unresolved").status_code == 404


def test_annotations_bulk_lookup(client: TestClient) -> None:
    # Empty query -> empty list, no error.
    assert client.get("/annotations").json() == []

    from app.db import SessionLocal
    from app.models import Annotation

    session = SessionLocal()
    session.add(
        Annotation(
            state_hash="h_cached",
            kind="PHONE_FIELD",
            action="type",
            dummy_kind="phone",
            then_="continue",
            confidence=0.9,
            model="claude-haiku-4-5-20251001",
        )
    )
    session.commit()
    session.close()

    resp = client.get("/annotations", params={"state_hash": ["h_cached", "nonexistent"]})
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["state_hash"] == "h_cached"
    assert body[0]["kind"] == "PHONE_FIELD"
    assert body[0]["then"] == "continue"


def test_ingest_backfills_missing_interior_parents(client: TestClient) -> None:
    # A crash-resume gap: children uploaded WITHOUT their root/menu parents (the orphaned-menu bug).
    # Missing: "*555#" (root) and "*555#>4" (a menu). Present: their children.
    payload = {
        "operator": "Moov", "network_name": "Moov BF", "root_code": "*555#",
        "nodes": [
            {"path": "*555#>1", "state_hash": "a", "kind": "INFO_LEAF", "redacted_text": "Solde"},
            {"path": "*555#>4>1", "state_hash": "b", "kind": "INFO_LEAF", "redacted_text": "X"},
            {"path": "*555#>4>2", "state_hash": "c", "kind": "PIN_GATE", "redacted_text": "PIN"},
        ],
        "edges": [
            {"from_path": "*555#", "input": "1", "to_state_hash": "a"},
            {"from_path": "*555#>4", "input": "1", "to_state_hash": "b"},
        ],
    }
    crawl_id = client.post("/crawls", json=payload).json()["id"]
    tree = client.get(f"/crawls/{crawl_id}/tree").json()
    paths = {n["path"] for n in tree["nodes"]}
    # Both missing parents were synthesized, so the tree is fully connected (no orphans).
    assert "*555#" in paths
    assert "*555#>4" in paths
    # Synthesized parents are MENU placeholders with no screen text, marked for the viewer.
    synth = next(n for n in tree["nodes"] if n["path"] == "*555#")
    assert synth["kind"] == "MENU"
    assert synth["note"] == "synthesized_parent"
    assert (synth["screen_text"] or "") == ""
    # every real child still has a valid parent chain up to the root
    for p in ["*555#>1", "*555#>4>1", "*555#>4>2"]:
        assert p in paths

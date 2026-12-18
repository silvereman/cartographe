"""Phase 1 — the EntryPoint child table under Network (docs/ENTRYPOINT_DISCOVERY.md).

Covers the data-model foundation: onboarding a network promotes its primary root to a canonical
EntryPoint, the API exposes the root set, and the startup backfill is idempotent + retroactive.
"""

from __future__ import annotations

from app.backfill import backfill_entry_points
from app.models import EntryPoint, Network


def test_post_network_creates_canonical_entry_point(client):
    r = client.post(
        "/networks",
        json={"name": "Moov Money BF", "operator": "Moov", "root_code": "*555#", "country": "BF"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["entry_points"]) == 1
    ep = body["entry_points"][0]
    assert ep["code"] == "*555#"
    assert ep["is_alias"] is False
    assert ep["alias_of_code"] is None
    assert ep["is_deep_crawled"] is True


def test_post_network_is_idempotent_no_duplicate_entry_point(client):
    payload = {"name": "Moov", "operator": "Moov", "root_code": "*555#", "country": "BF"}
    client.post("/networks", json=payload)
    r = client.post("/networks", json=payload)  # same network again
    assert r.status_code == 200
    assert len(r.json()["entry_points"]) == 1  # not duplicated


def test_get_networks_returns_entry_point_set(client):
    client.post(
        "/networks",
        json={"name": "Orange", "operator": "Orange", "root_code": "*144#", "country": "BF"},
    )
    r = client.get("/networks")
    assert r.status_code == 200
    net = r.json()[0]
    assert [ep["code"] for ep in net["entry_points"]] == ["*144#"]


def test_backfill_promotes_legacy_network_root(client, db_session):
    # A network that predates entry-point discovery: only a root_code, no EntryPoint row.
    net = Network(name="Legacy", operator="Telecel", root_code="*160#", country="BF")
    db_session.add(net)
    db_session.commit()
    assert db_session.query(EntryPoint).count() == 0

    created = backfill_entry_points(db_session)
    assert created == 1
    ep = db_session.query(EntryPoint).one()
    assert ep.network_id == net.id
    assert ep.code == "*160#"
    assert ep.alias_of is None
    assert ep.is_deep_crawled is True


def test_backfill_is_idempotent(client, db_session):
    net = Network(name="Legacy", operator="Telecel", root_code="*160#", country="BF")
    db_session.add(net)
    db_session.commit()

    assert backfill_entry_points(db_session) == 1
    assert backfill_entry_points(db_session) == 0  # second run creates nothing
    assert db_session.query(EntryPoint).count() == 1


def test_entry_points_deleted_with_network(client, db_session):
    net = Network(name="X", operator="Op", root_code="*100#", country="BF")
    net.entry_points.append(EntryPoint(code="*100#", alias_of=None))
    db_session.add(net)
    db_session.commit()
    db_session.delete(net)
    db_session.commit()
    assert db_session.query(EntryPoint).count() == 0  # cascade


def test_network_with_aliases_deletes_cleanly(client, db_session):
    # Regression: deleting a network that has an ALIAS entry point must not trip the self-FK
    # (alias -> canonical). Needs ON DELETE CASCADE on entry_points.alias_of + passive_deletes.
    net = Network(name="Moov", operator="Moov", root_code="*555#", country="BF")
    db_session.add(net)
    db_session.flush()
    canon = EntryPoint(network_id=net.id, code="*555#", alias_of=None)
    db_session.add(canon)
    db_session.flush()
    db_session.add(EntryPoint(network_id=net.id, code="*200#", alias_of=canon.id))
    db_session.commit()

    db_session.delete(net)
    db_session.commit()  # must not raise a ForeignKeyViolation
    assert db_session.query(EntryPoint).count() == 0

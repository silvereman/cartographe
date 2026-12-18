"""Phase 6 — the junk-network cleanup: collapse 0-crawl duplicate networks into their operator's
real network, folding their root into its entry-point set (docs/ENTRYPOINT_DISCOVERY.md cleanup)."""

from __future__ import annotations

from app.models import Crawl, EntryPoint, Network
from scripts.cleanup_junk_networks import cleanup, find_junk


def _network(db, operator, root, *, with_crawl=False):
    n = Network(name=f"{operator} {root}", operator=operator, root_code=root, country="BF")
    db.add(n)
    db.flush()
    n.entry_points.append(EntryPoint(code=root, alias_of=None))
    if with_crawl:
        db.add(Crawl(network_id=n.id, status="complete"))
    db.commit()
    return n


def test_finds_zero_crawl_duplicate_as_junk(client, db_session):
    real = _network(db_session, "Moov", "*555#", with_crawl=True)
    junk = _network(db_session, "Moov", "*128#")  # same operator, no crawls
    pairs = find_junk(db_session)
    assert len(pairs) == 1
    junk_net, survivor = pairs[0]
    assert junk_net.id == junk.id
    assert survivor.id == real.id


def test_network_with_crawls_is_never_junk(client, db_session):
    _network(db_session, "Moov", "*555#", with_crawl=True)
    _network(db_session, "Moov", "*128#", with_crawl=True)  # both real
    assert find_junk(db_session) == []


def test_apply_merges_root_and_deletes_junk(client, db_session):
    real = _network(db_session, "Moov", "*555#", with_crawl=True)
    junk = _network(db_session, "Moov", "*128#")
    cleanup(db_session, apply=True)

    # junk gone
    assert db_session.get(Network, junk.id) is None
    # its root folded into the survivor's entry-point set
    eps = db_session.query(EntryPoint).filter(EntryPoint.network_id == real.id).all()
    codes = {ep.code for ep in eps}
    assert codes == {"*555#", "*128#"}


def test_dry_run_changes_nothing(client, db_session):
    _network(db_session, "Moov", "*555#", with_crawl=True)
    junk = _network(db_session, "Moov", "*128#")
    cleanup(db_session, apply=False)  # default dry run
    assert db_session.get(Network, junk.id) is not None  # still there


def test_orphan_junk_without_survivor_is_skipped(client, db_session):
    # A 0-crawl network whose operator has NO real network is left alone (could be a real
    # not-yet-crawled onboard, not a typo — don't guess).
    solo = _network(db_session, "Telecel", "*160#")  # no crawl, no sibling
    cleanup(db_session, apply=True)
    assert db_session.get(Network, solo.id) is not None

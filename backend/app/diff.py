"""Diff engine (M5) — the actual product: "what changed overnight" between two
COMPLETE snapshots of a network. See docs/DESIGN.md §10.

Only `crawls.status == "complete"` rows are eligible as a baseline (docs/DATA_MODEL.md
"Diff baseline rule") — enforced here, not in the schema. networkx loads each crawl's
nodes+edges into a DiGraph keyed on `path` (docs/DESIGN.md §3, §9); the diff itself is a
straight set comparison over those graphs:
  - added   — paths present in b, absent in a (a new branch overnight).
  - removed — paths present in a, absent in b (a code/option disappeared).
  - changed — same path, different `state_content_id` (promo amount/wording changed).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import networkx as nx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Crawl, Diff, Network, Node, StateContent


@dataclass(frozen=True)
class _CrawlGraph:
    crawl_id: int
    graph: nx.DiGraph


def _load_crawl_graph(session: Session, crawl_id: int) -> _CrawlGraph:
    """One DiGraph per crawl, node keyed on `path` (the thing that's stable across
    crawls of the same network), carrying the content needed to detect a "changed" node."""
    rows = session.execute(
        select(Node, StateContent)
        .join(StateContent, Node.state_content_id == StateContent.id)
        .where(Node.crawl_id == crawl_id)
    ).all()

    graph = nx.DiGraph()
    for n, sc in rows:
        graph.add_node(
            n.path,
            state_content_id=n.state_content_id,
            state_hash=sc.state_hash,
            kind=sc.kind,
            screen_text=sc.screen_text,
        )

    return _CrawlGraph(crawl_id=crawl_id, graph=graph)


def _require_complete(session: Session, crawl_id: int) -> Crawl:
    crawl = session.get(Crawl, crawl_id)
    if crawl is None:
        raise ValueError(f"crawl {crawl_id} not found")
    if crawl.status != "complete":
        raise ValueError(
            f"crawl {crawl_id} has status={crawl.status!r}; only 'complete' snapshots "
            "are eligible as a diff baseline (docs/DATA_MODEL.md)"
        )
    return crawl


def compute_diff(
    session: Session, crawl_a_id: int, crawl_b_id: int
) -> dict[str, list[dict[str, Any]]]:
    """Compare two COMPLETE snapshots of the SAME network. Raises ValueError if either
    crawl isn't complete or they belong to different networks."""
    crawl_a = _require_complete(session, crawl_a_id)
    crawl_b = _require_complete(session, crawl_b_id)
    if crawl_a.network_id != crawl_b.network_id:
        raise ValueError("crawl_a and crawl_b belong to different networks")

    ga = _load_crawl_graph(session, crawl_a_id).graph
    gb = _load_crawl_graph(session, crawl_b_id).graph

    paths_a = set(ga.nodes)
    paths_b = set(gb.nodes)

    added = [_node_summary(gb, p) for p in sorted(paths_b - paths_a)]
    removed = [_node_summary(ga, p) for p in sorted(paths_a - paths_b)]
    changed = [
        {
            "path": p,
            "before": _node_summary(ga, p),
            "after": _node_summary(gb, p),
        }
        for p in sorted(paths_a & paths_b)
        if ga.nodes[p]["state_content_id"] != gb.nodes[p]["state_content_id"]
    ]
    return {"added": added, "removed": removed, "changed": changed}


def _node_summary(graph: nx.DiGraph, path: str) -> dict[str, Any]:
    data = graph.nodes[path]
    return {
        "path": path,
        "kind": data["kind"],
        "state_hash": data["state_hash"],
        "screen_text": data["screen_text"],
    }


def _previous_complete_crawl(
    session: Session, network_id: int, before_crawl_id: int
) -> Crawl | None:
    return session.scalar(
        select(Crawl)
        .where(
            Crawl.network_id == network_id,
            Crawl.status == "complete",
            Crawl.id < before_crawl_id,
        )
        .order_by(Crawl.id.desc())
        .limit(1)
    )


def diff_against_previous(session: Session, network_id: int) -> Diff | None:
    """Diff a network's latest `complete` crawl against the `complete` crawl before it.
    Returns None if there's no prior complete snapshot to diff against (first map, or
    every crawl so far is still partial/running). Idempotent in spirit but NOT
    deduped against an existing diffs row for the same pair -- callers that re-run this
    after no new complete crawl will produce a duplicate row; the feed reads the latest."""
    network = session.get(Network, network_id)
    if network is None:
        raise ValueError(f"network {network_id} not found")

    latest = session.scalar(
        select(Crawl)
        .where(Crawl.network_id == network_id, Crawl.status == "complete")
        .order_by(Crawl.id.desc())
        .limit(1)
    )
    if latest is None:
        return None

    previous = _previous_complete_crawl(session, network_id, latest.id)
    if previous is None:
        return None

    # Don't re-diff a pair we've already recorded. The M6 auto-pipeline calls this on every
    # complete crawl; without this guard a night that produced no NEW complete crawl would make a
    # duplicate Diff row and re-fire every watchlist alert. Keyed on the (crawl_a, crawl_b) pair.
    existing = session.scalar(
        select(Diff).where(
            Diff.network_id == network_id,
            Diff.crawl_a == previous.id,
            Diff.crawl_b == latest.id,
        )
    )
    if existing is not None:
        return None

    delta = compute_diff(session, previous.id, latest.id)
    diff = Diff(
        network_id=network_id,
        crawl_a=previous.id,
        crawl_b=latest.id,
        added=delta["added"],
        removed=delta["removed"],
        changed=delta["changed"],
    )
    # M7: a one-line French summary of the delta so a customer reads meaning, not a path set.
    # Local import avoids a cycle (notify imports nothing from diff, but keep the seam clean).
    from app.summarize import summarize_diff

    diff.summary = summarize_diff(network.name, delta)
    session.add(diff)
    session.commit()
    return diff

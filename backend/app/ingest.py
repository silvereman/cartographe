"""Ingest an uploaded crawl: upsert the network, persist nodes/edges, compute status.

Status follows docs/DESIGN.md §7 — derived from the stored nodes, never a cached counter:
  - complete : no PENDING_AI/UNKNOWN nodes AND every non-terminal node has an outgoing edge
  - partial  : otherwise (something still unresolved)
Only `complete` crawls are eligible as diff baselines (enforced later by the diff job).

Storage is content-addressed (StateContent, keyed on (state_hash, screen_text)) so the
same screen observed across many crawls is stored once; Node is a thin per-crawl pointer.
A patch crawl (data.is_patch) re-dials only flagged paths; ingest reassembles a
complete-looking tree by copying forward every untouched path from the network's
previous crawl, pointing at the SAME content row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Crawl, Edge, Heartbeat, Job, Network, Node, StateContent
from app.schemas import CrawlIn, NodeIn

# Kinds the crawler does not descend from (mirror of the Kotlin ScreenKind.isTerminal).
_TERMINAL_KINDS = {"PIN_GATE", "CONFIRMATION", "INFO_LEAF"}
_UNRESOLVED_KINDS = {"PENDING_AI", "UNKNOWN"}


@dataclass(frozen=True)
class _ResolvedNode:
    """A Node bridge row paired with the kind/terminality of its content — what
    compute_status needs, without it having to know about StateContent at all."""

    path: str
    kind: str
    is_terminal: bool


def get_or_create_network(session: Session, data: CrawlIn) -> Network:
    network = session.scalar(
        select(Network).where(
            Network.operator == data.operator,
            Network.root_code == data.root_code,
            Network.country == data.country,
        )
    )
    if network is None:
        network = Network(
            name=data.network_name,
            operator=data.operator,
            root_code=data.root_code,
            country=data.country,
        )
        session.add(network)
        session.flush()  # assign id
    return network


def compute_status(nodes: list[_ResolvedNode], edges: list[Edge]) -> str:
    """Derive crawl status from the persisted graph (trust the ledger, not a counter)."""
    if any(n.kind in _UNRESOLVED_KINDS for n in nodes):
        return "partial"
    paths_with_outgoing = {e.from_path for e in edges}
    for n in nodes:
        if not n.is_terminal and n.path not in paths_with_outgoing:
            return "partial"  # a non-terminal node with nowhere to go → not fully explored
    return "complete"


def get_or_create_state_contents(
    session: Session, crawl_id: int, nodes_in: list[NodeIn]
) -> dict[tuple[str, str | None], StateContent]:
    """One batched lookup + insert pass for all of an upload's (state_hash, screen_text)
    pairs. Reuses an existing row; a state_hash seen before with DIFFERENT screen_text
    gets a NEW variant row (never overwritten) — see StateContent's docstring.
    """
    # Input-rejection -> INFO_LEAF (docs/DESIGN.md §8) is applied BEFORE the content lookup,
    # mirroring CrawlEngine.visit()'s on-device order: the override changes the content
    # key itself (kind is part of identity), not just a display-time fact.
    def resolved_kind(n: NodeIn) -> str:
        return "INFO_LEAF" if n.note == "input_rejected" else n.kind

    wanted_hashes = {n.state_hash for n in nodes_in}
    existing: dict[tuple[str, str | None], StateContent] = {}
    if wanted_hashes:
        rows = session.scalars(
            select(StateContent).where(StateContent.state_hash.in_(wanted_hashes))
        ).all()
        for row in rows:
            existing[(row.state_hash, row.screen_text)] = row

    by_key: dict[tuple[str, str | None], StateContent] = {}
    for n in nodes_in:
        text = n.redacted_text or None
        key = (n.state_hash, text)
        if key in existing:
            by_key[key] = existing[key]
            continue
        if key in by_key:
            continue
        kind = resolved_kind(n)
        content = StateContent(
            state_hash=n.state_hash,
            screen_text=text,
            kind=kind,
            is_terminal=kind in _TERMINAL_KINDS,
            first_seen_crawl_id=crawl_id,
        )
        session.add(content)
        session.flush()
        existing[key] = content
        by_key[key] = content
    return by_key


def _previous_crawl(session: Session, network_id: int, exclude_crawl_id: int) -> Crawl | None:
    return session.scalar(
        select(Crawl)
        .where(Crawl.network_id == network_id, Crawl.id != exclude_crawl_id)
        .order_by(Crawl.id.desc())
        .limit(1)
    )


def _parent_path(path: str) -> str | None:
    """The path one level up: "*555#>4>1" -> "*555#>4"; a bare root -> None."""
    return path.rsplit(">", 1)[0] if ">" in path else None


def synthesize_missing_parents(
    session: Session, crawl_id: int, nodes: list[Node], edges: list[Edge]
) -> list[Node]:
    """Fill interior nodes an upload references but doesn't include, so the tree never orphans.

    A crawl can legitimately arrive with a gap: an older device build lost its in-memory node map
    on a crash-resume and re-uploaded descendants without their popped ancestor (the orphaned-menu
    bug). Rather than render 8 subtrees under a fake origin, we synthesize a minimal MENU
    placeholder for every referenced-but-absent parent — a real tree node children can hang on.

    "Referenced" = it's a `from_path` of some edge, or the parent of some present node. We walk UP
    from every present path so a two-level gap (parent AND grandparent missing) is fully filled.
    Placeholders share ONE synthetic StateContent (kind MENU, no screen text) so they're cheap and
    visually marked as reconstructed (empty text -> the viewer shows a bare menu node).
    """
    present = {n.path for n in nodes}
    wanted: set[str] = set()
    # every present node's ancestor chain
    for n in list(nodes):
        p = _parent_path(n.path)
        while p is not None and p not in present and p not in wanted:
            wanted.add(p)
            p = _parent_path(p)
    # every edge's from_path (a parent by definition)
    for e in edges:
        p = e.from_path
        while p is not None and p not in present and p not in wanted:
            wanted.add(p)
            p = _parent_path(p)
    if not wanted:
        return []

    placeholder = StateContent(
        state_hash="__synth_parent__",
        screen_text=None,
        kind="MENU",
        is_terminal=False,
        first_seen_crawl_id=crawl_id,
    )
    session.add(placeholder)
    session.flush()
    return [
        Node(
            crawl_id=crawl_id,
            network_id=nodes[0].network_id if nodes else None,
            path=path,
            state_content_id=placeholder.id,
            note="synthesized_parent",
            copied_forward=False,
        )
        for path in sorted(wanted)
    ]


def ingest_crawl(session: Session, data: CrawlIn) -> Crawl:
    network = get_or_create_network(session, data)

    crawl = Crawl(
        network_id=network.id,
        device_id=data.device_id,
        job_id=data.job_id,
        sim_msisdn=data.sim_msisdn,
        pass_number=data.pass_number,
        status="running",
    )
    session.add(crawl)
    session.flush()

    content_by_key = get_or_create_state_contents(session, crawl.id, data.nodes)

    nodes = [
        Node(
            crawl_id=crawl.id,
            network_id=network.id,
            path=n.path,
            state_content_id=content_by_key[(n.state_hash, n.redacted_text or None)].id,
            note=n.note,
            copied_forward=False,
        )
        for n in data.nodes
    ]
    edges = [
        Edge(
            crawl_id=crawl.id,
            from_path=e.from_path,
            input=e.input,
            to_state_hash=e.to_state_hash,
            is_loop=e.is_loop,
        )
        for e in data.edges
    ]

    if data.is_patch:
        previous = _previous_crawl(session, network.id, crawl.id)
        if previous is None:
            raise HTTPException(
                status_code=400,
                detail="is_patch=true but this network has no previous crawl to patch",
            )

        uploaded_paths = {n.path for n in data.nodes}
        prior_nodes = session.scalars(select(Node).where(Node.crawl_id == previous.id)).all()
        for prior in prior_nodes:
            if prior.path in uploaded_paths:
                continue
            nodes.append(
                Node(
                    crawl_id=crawl.id,
                    network_id=network.id,
                    path=prior.path,
                    state_content_id=prior.state_content_id,
                    note=prior.note,
                    copied_forward=True,
                )
            )

        uploaded_from_paths = {e.from_path for e in data.edges}
        prior_edges = session.scalars(select(Edge).where(Edge.crawl_id == previous.id)).all()
        for prior_edge in prior_edges:
            if prior_edge.from_path in uploaded_from_paths:
                continue
            edges.append(
                Edge(
                    crawl_id=crawl.id,
                    from_path=prior_edge.from_path,
                    input=prior_edge.input,
                    to_state_hash=prior_edge.to_state_hash,
                    is_loop=prior_edge.is_loop,
                )
            )

    # Backfill any interior node the upload references but omits (crash-resume gap), so the tree
    # never orphans its descendants under a synthetic origin. Runs AFTER the patch copy-forward so
    # copied-forward paths count as present.
    synthesized = synthesize_missing_parents(session, crawl.id, nodes, edges)
    nodes.extend(synthesized)

    session.add_all(nodes)
    session.add_all(edges)
    session.add_all(
        Heartbeat(
            crawl_id=crawl.id,
            nodes_done=h.nodes_done,
            frontier_left=h.frontier_left,
            last_screen_kind=h.last_screen_kind,
        )
        for h in data.heartbeats
    )
    session.flush()

    content_ids = {n.state_content_id for n in nodes}
    content_by_id = {
        c.id: c
        for c in session.scalars(select(StateContent).where(StateContent.id.in_(content_ids))).all()
    }
    resolved = [
        _ResolvedNode(
            path=n.path,
            kind=content_by_id[n.state_content_id].kind,
            is_terminal=content_by_id[n.state_content_id].is_terminal,
        )
        for n in nodes
    ]

    crawl.status = compute_status(resolved, edges)
    crawl.finished_at = datetime.now(UTC)

    # Freshness (M7): stamp ONLY the content this crawl actually re-dialed this run — the uploaded
    # nodes (content_by_key). Copied-forward rows from a patch crawl were NOT re-verified tonight
    # (that's the whole point of a patch: skip the unchanged paths), so claiming we verified them
    # now would be a false freshness signal — and freshness is the product. Their last_verified_at
    # correctly stays at whenever they were last actually dialed.
    verified_at = datetime.now(UTC)
    for content in content_by_key.values():
        content.last_verified_at = verified_at

    # M6: close the loop with the job that produced this crawl (peek-then-pop at fleet level — the
    # job leaves the queue only now that its result is safely ingested).
    if data.job_id is not None:
        job = session.get(Job, data.job_id)
        if job is not None:
            job.status = "uploaded"
            job.crawl_id = crawl.id
            job.lease_expires_at = None

    session.commit()
    return crawl

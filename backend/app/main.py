"""Cartographe backend — FastAPI app: ingest crawls, store the graph, serve the tree."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path as FsPath

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.annotate import annotate_unresolved_nodes
from app.backfill import backfill_entry_points
from app.control import (
    LEASE_TTL,
    apply_cancel_flag,
    enqueue_nightly_jobs,
    enqueue_one,
    fleet_health,
    lease_next_job,
    list_jobs,
    register_device,
    report_job_outcome,
)
from app.db import Base, SessionLocal, engine, get_session
from app.diff import diff_against_previous
from app.discover import ingest_discovery, require_network_for_discovery
from app.ingest import ingest_crawl
from app.models import (
    Annotation,
    Crawl,
    Device,
    Diff,
    Edge,
    EntryPoint,
    EntryPointDiff,
    Heartbeat,
    Job,
    Network,
    Node,
    StateContent,
    Watchlist,
)
from app.notify import fan_out_diff
from app.schema_sync import sync_additive_columns
from app.schemas import (
    AnnotationOut,
    CrawlIn,
    CrawlOut,
    DeviceHeartbeatIn,
    DeviceOut,
    DeviceRegisterIn,
    DiffChangedOut,
    DiffNodeOut,
    DiffOut,
    DiscoverIn,
    DiscoverOut,
    EdgeIn,
    EnqueueIn,
    EntryPointDiffOut,
    EntryPointOut,
    JobListOut,
    JobOut,
    JobOutcomeIn,
    NetworkIn,
    NetworkOut,
    NodeOut,
    TreeOut,
    WatchlistIn,
    WatchlistOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Create any missing tables, then additively add any missing columns on tables that predate
    # them (create_all does the former but never the latter). Real migrations come later (Alembic).
    Base.metadata.create_all(engine)
    sync_additive_columns(engine)
    # Data backfills the new schema assumes (create_all makes the table; this fills the rows):
    # every Network needs its primary root promoted to a canonical EntryPoint.
    with SessionLocal() as session:
        backfill_entry_points(session)
    yield


app = FastAPI(title="Cartographe", version="0.1.0", lifespan=lifespan)


_VIEWER = FsPath(__file__).parent / "static" / "viewer.html"


@app.get("/")
def viewer() -> FileResponse:
    """The browser viewer (static single page) that lists crawls and renders a tree."""
    return FileResponse(_VIEWER)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/crawls")
def list_crawls(session: Session = Depends(get_session)) -> list[dict[str, object]]:
    """All crawls, newest first — what the viewer lists."""
    crawls = session.scalars(select(Crawl).order_by(Crawl.id.desc())).all()
    out: list[dict[str, object]] = []
    for c in crawls:
        node_count = session.scalar(
            select(func.count()).select_from(Node).where(Node.crawl_id == c.id)
        )
        out.append(
            {
                "id": c.id,
                "network_id": c.network_id,
                "status": c.status,
                "node_count": node_count or 0,
                "started_at": c.started_at.isoformat() if c.started_at else None,
            }
        )
    return out


@app.post("/crawls", response_model=CrawlOut)
def post_crawl(data: CrawlIn, session: Session = Depends(get_session)) -> CrawlOut:
    crawl = ingest_crawl(session, data)
    # M6: when a job-issued crawl lands, run the post-ingest pipeline the operator used to trigger
    # by hand — annotate leftovers, and if the tree is complete, diff it and fan out any alerts.
    # A hand upload (no job_id) keeps today's behaviour: nothing auto-runs.
    if data.job_id is not None:
        run_post_ingest_pipeline(session, crawl.network_id, crawl.status)
    return CrawlOut(
        id=crawl.id,
        network_id=crawl.network_id,
        status=crawl.status,
        node_count=len(data.nodes),
        edge_count=len(data.edges),
    )


def run_post_ingest_pipeline(session: Session, network_id: int, status: str) -> None:
    """After an autonomous crawl: annotate unresolved screens (cached, so cheap after warm-up),
    then — only if the crawl came back `complete` — compute the diff vs the previous complete
    snapshot and fire watchlist alerts. Failures here never break ingest; the crawl is already
    saved and the next tick retries the derived work."""
    try:
        annotate_unresolved_nodes(session)
    except Exception:  # noqa: BLE001 — annotation is best-effort; a bad key/screen must not 500 ingest
        session.rollback()
    if status != "complete":
        return
    try:
        diff = diff_against_previous(session, network_id)
    except ValueError:
        return
    if diff is not None:
        fan_out_diff(session, diff)


@app.post("/annotate")
def post_annotate(session: Session = Depends(get_session)) -> dict[str, int]:
    """Run the AI annotation pass (M4): classify every PENDING_AI/UNKNOWN node not
    already cached by state_hash, batched across all crawls. See docs/AI_ANNOTATION_PROTOCOL.md."""
    return annotate_unresolved_nodes(session)


@app.get("/annotations", response_model=list[AnnotationOut])
def get_annotations(
    state_hash: list[str] = Query(default=[]),
    session: Session = Depends(get_session),
) -> list[AnnotationOut]:
    """Bulk cache lookup: the device sends the state_hashes of screens it parked as UNKNOWN
    on a prior pass, and pulls back any cached verdict so it can resolve them deterministically
    on the next crawl instead of recording them UNKNOWN again (docs/AI_ANNOTATION_PROTOCOL.md)."""
    if not state_hash:
        return []
    annotations = session.scalars(
        select(Annotation).where(Annotation.state_hash.in_(state_hash))
    ).all()
    return [
        AnnotationOut(
            state_hash=a.state_hash,
            kind=a.kind,
            action=a.action,
            dummy_kind=a.dummy_kind,
            then=a.then_,
            confidence=a.confidence,
        )
        for a in annotations
    ]


@app.get("/crawls/{crawl_id}/unresolved")
def get_unresolved(crawl_id: int, session: Session = Depends(get_session)) -> list[str]:
    """The distinct state_hashes of UNKNOWN/PENDING_AI nodes from one crawl — what the device
    should ask /annotations for before its next pass on this network."""
    crawl = session.get(Crawl, crawl_id)
    if crawl is None:
        raise HTTPException(status_code=404, detail="crawl not found")
    hashes = session.scalars(
        select(StateContent.state_hash)
        .join(Node, Node.state_content_id == StateContent.id)
        .where(Node.crawl_id == crawl_id, StateContent.kind.in_(["UNKNOWN", "PENDING_AI"]))
        .distinct()
    ).all()
    return list(hashes)


@app.get("/crawls/{crawl_id}/tree", response_model=TreeOut)
def get_tree(crawl_id: int, session: Session = Depends(get_session)) -> TreeOut:
    crawl = session.get(Crawl, crawl_id)
    if crawl is None:
        raise HTTPException(status_code=404, detail="crawl not found")

    rows = session.execute(
        select(Node, StateContent)
        .join(StateContent, Node.state_content_id == StateContent.id)
        .where(Node.crawl_id == crawl_id)
    ).all()
    edges = session.scalars(select(Edge).where(Edge.crawl_id == crawl_id)).all()
    return TreeOut(
        crawl_id=crawl.id,
        status=crawl.status,
        nodes=[
            NodeOut(
                path=n.path,
                state_hash=sc.state_hash,
                kind=sc.kind,
                is_terminal=sc.is_terminal,
                note=n.note,
                screen_text=sc.screen_text,
            )
            for n, sc in rows
        ],
        edges=[
            EdgeIn(
                from_path=e.from_path,
                input=e.input,
                to_state_hash=e.to_state_hash,
                is_loop=e.is_loop,
            )
            for e in edges
        ],
    )


def _diff_to_out(d: Diff) -> DiffOut:
    return DiffOut(
        id=d.id,
        network_id=d.network_id,
        crawl_a=d.crawl_a,
        crawl_b=d.crawl_b,
        added=[DiffNodeOut(**n) for n in (d.added or [])],
        removed=[DiffNodeOut(**n) for n in (d.removed or [])],
        changed=[
            DiffChangedOut(
                path=c["path"],
                before=DiffNodeOut(**c["before"]),
                after=DiffNodeOut(**c["after"]),
            )
            for c in (d.changed or [])
        ],
        summary=d.summary,
        created_at=d.created_at.isoformat() if d.created_at else "",
    )


@app.post("/networks/{network_id}/diff", response_model=DiffOut | None)
def post_diff(network_id: int, session: Session = Depends(get_session)) -> DiffOut | None:
    """Compute the diff (M5, docs/DESIGN.md §10) between the network's latest `complete`
    crawl and the `complete` crawl before it, and persist it. Returns null if there's no
    prior complete snapshot to diff against yet."""
    if session.get(Network, network_id) is None:
        raise HTTPException(status_code=404, detail="network not found")
    try:
        diff = diff_against_previous(session, network_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _diff_to_out(diff) if diff is not None else None


@app.get("/networks/{network_id}/diffs", response_model=list[DiffOut])
def get_diffs(network_id: int, session: Session = Depends(get_session)) -> list[DiffOut]:
    """The 'what changed overnight' feed for a network, newest first."""
    if session.get(Network, network_id) is None:
        raise HTTPException(status_code=404, detail="network not found")
    diffs = session.scalars(
        select(Diff).where(Diff.network_id == network_id).order_by(Diff.id.desc())
    ).all()
    return [_diff_to_out(d) for d in diffs]


# ---- M6 control plane: the device is dumb, the backend drives it ----------------------------


@app.post("/devices/register", response_model=DeviceOut)
def post_register_device(
    data: DeviceRegisterIn, session: Session = Depends(get_session)
) -> DeviceOut:
    """A device announcing itself (M6). Called on every poll — idempotent upsert on device_uid."""
    register_device(
        session,
        device_uid=data.device_uid,
        label=data.label,
        app_version=data.app_version,
        operators=data.operators,
        battery_pct=data.battery_pct,
        charging=data.charging,
    )
    # Return the fleet-view shape so the app can display its own status if it wants.
    row = next(r for r in fleet_health(session) if r["device_uid"] == data.device_uid)
    return DeviceOut(**row)


@app.get("/devices/{device_uid}/jobs/next", response_model=JobOut | None)
def get_next_job(device_uid: str, session: Session = Depends(get_session)) -> JobOut | None:
    """Lease the next job for this device (M6). 204-equivalent (null body) when idle or paused.
    The device runs the returned `config` verbatim — nothing crawl-specific lives in the APK."""
    device = session.scalar(select(Device).where(Device.device_uid == device_uid))
    if device is None:
        raise HTTPException(status_code=404, detail="device not registered")
    job = lease_next_job(session, device)
    if job is None:
        return None
    return JobOut(id=job.id, network_id=job.network_id, kind=job.kind, config=job.config)


@app.post("/devices/{device_uid}/heartbeat")
def post_device_heartbeat(
    device_uid: str, data: DeviceHeartbeatIn, session: Session = Depends(get_session)
) -> dict[str, bool]:
    """A live progress ping during a running job (M6). Persists the ping and returns the kill
    switch state so the device aborts promptly when an operator cancels the job."""
    device = session.scalar(select(Device).where(Device.device_uid == device_uid))
    if device is None:
        raise HTTPException(status_code=404, detail="device not registered")
    device.last_seen_at = func.now()
    if data.job_id is not None:
        job = session.get(Job, data.job_id)
        if job is not None and job.status in ("leased", "running"):
            job.status = "running"
            # Renew the lease: a live heartbeat proves the device is still working, so a long crawl
            # (big tree + replays) must NOT have its lease reclaimed and the job re-issued mid-run.
            # This is what makes LEASE_TTL a "silence" timeout, not a hard crawl-duration cap.
            job.lease_expires_at = datetime.now(UTC) + LEASE_TTL
    session.add(
        Heartbeat(
            job_id=data.job_id,
            device_id=device.id,
            nodes_done=data.nodes_done,
            frontier_left=data.frontier_left,
            last_screen_kind=data.last_screen_kind,
        )
    )
    session.commit()
    return {"cancelled": apply_cancel_flag(session, data.job_id)}


@app.post("/jobs/{job_id}/failed")
def post_job_failed(
    job_id: int, data: JobOutcomeIn, session: Session = Depends(get_session)
) -> dict[str, str]:
    """The device reporting a job it couldn't complete (M6). The scheduler re-queues it under the
    attempt cap next tick; a completed job needs no call — its crawl upload carries job_id."""
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    report_job_outcome(session, job, data.reason)
    return {"status": job.status}


@app.post("/jobs/{job_id}/cancel")
def post_job_cancel(job_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    """Kill switch for a single job (M6): flag it cancelled so the running device aborts at its
    next heartbeat, and take it out of the queue if it hasn't started."""
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    job.cancelled = True
    if job.status == "queued":
        job.status = "cancelled"
    session.commit()
    return {"status": job.status}


@app.post("/devices/{device_uid}/pause")
def post_device_pause(
    device_uid: str, paused: bool = Query(default=True), session: Session = Depends(get_session)
) -> dict[str, bool]:
    """Kill switch for a whole device (M6): a paused device is never leased a job."""
    device = session.scalar(select(Device).where(Device.device_uid == device_uid))
    if device is None:
        raise HTTPException(status_code=404, detail="device not registered")
    device.paused = paused
    session.commit()
    return {"paused": device.paused}


@app.get("/devices", response_model=list[DeviceOut])
def get_devices(session: Session = Depends(get_session)) -> list[DeviceOut]:
    """Fleet health view (M6): is each phone alive, crawling, and when did it last finish."""
    return [DeviceOut(**row) for row in fleet_health(session)]


def _network_out(net: Network) -> NetworkOut:
    """Assemble a NetworkOut with its entry-point set, resolving each alias to the canonical code
    it points at (for display) rather than an opaque id."""
    by_id = {ep.id: ep for ep in net.entry_points}
    entry_points = [
        EntryPointOut(
            id=ep.id,
            code=ep.code,
            is_alias=ep.alias_of is not None,
            alias_of_code=(by_id[ep.alias_of].code if ep.alias_of in by_id else None),
            is_deep_crawled=ep.is_deep_crawled,
            last_verified_at=ep.last_verified_at.isoformat() if ep.last_verified_at else None,
        )
        # Canonical roots first, then their aliases; stable by code within each group.
        for ep in sorted(net.entry_points, key=lambda e: (e.alias_of is not None, e.code))
    ]
    return NetworkOut(
        id=net.id, name=net.name, operator=net.operator,
        root_code=net.root_code, country=net.country, entry_points=entry_points,
    )


@app.post("/networks", response_model=NetworkOut)
def post_network(data: NetworkIn, session: Session = Depends(get_session)) -> NetworkOut:
    """Onboard a network to crawl (M6). Idempotent on (operator, root_code, country): registering
    it is what lets the scheduler enqueue the first autonomous job before any crawl exists.

    A brand-new network gets its primary root promoted to a canonical EntryPoint immediately, so
    the multi-root view and the scheduler's per-root fan-out never see an empty set."""
    existing = session.scalar(
        select(Network).where(
            Network.operator == data.operator,
            Network.root_code == data.root_code,
            Network.country == data.country,
        )
    )
    net = existing or Network(
        name=data.name, operator=data.operator, root_code=data.root_code, country=data.country
    )
    if existing is None:
        session.add(net)
        session.flush()  # assign net.id before creating its entry point
        net.entry_points.append(
            EntryPoint(code=net.root_code, alias_of=None, is_deep_crawled=True)
        )
        session.commit()
    return _network_out(net)


@app.get("/networks", response_model=list[NetworkOut])
def get_networks(session: Session = Depends(get_session)) -> list[NetworkOut]:
    return [
        _network_out(n)
        for n in session.scalars(select(Network).order_by(Network.id)).all()
    ]


@app.post("/discover", response_model=DiscoverOut)
def post_discover(data: DiscoverIn, session: Session = Depends(get_session)) -> DiscoverOut:
    """Ingest an entry-point sweep (docs/ENTRYPOINT_DISCOVERY.md): reconcile the reported root set
    into the network's EntryPoint rows, group aliases, and record any newly-appeared root as a
    "what changed" signal. Closes the issuing job if `job_id` is set."""
    require_network_for_discovery(session, data)
    result = ingest_discovery(session, data)
    if data.job_id is not None:
        job = session.get(Job, data.job_id)
        if job is not None:
            job.status = "uploaded"
            job.lease_expires_at = None
            session.commit()
    return DiscoverOut(
        network_id=result.network_id,
        canonical_count=result.canonical_count,
        alias_count=result.alias_count,
        added_codes=result.added_codes,
    )


@app.get("/networks/{network_id}/entry-point-diffs", response_model=list[EntryPointDiffOut])
def get_entry_point_diffs(
    network_id: int, session: Session = Depends(get_session)
) -> list[EntryPointDiffOut]:
    """The root-set change history for a network — new service lines detected over time."""
    rows = session.scalars(
        select(EntryPointDiff)
        .where(EntryPointDiff.network_id == network_id)
        .order_by(EntryPointDiff.id.desc())
    ).all()
    return [
        EntryPointDiffOut(
            id=d.id,
            network_id=d.network_id,
            added=d.added or [],
            removed=d.removed or [],
            summary=d.summary,
            created_at=d.created_at.isoformat() if d.created_at else "",
        )
        for d in rows
    ]


@app.post("/schedule/tick")
def post_schedule_tick(session: Session = Depends(get_session)) -> dict[str, int]:
    """Enqueue one job per (network, active device) that lacks live work, and re-queue recoverable
    failures (M6). Meant to be hit by a nightly cron; also callable by hand to kick a run."""
    return enqueue_nightly_jobs(session)


@app.get("/jobs", response_model=list[JobListOut])
def get_jobs(session: Session = Depends(get_session)) -> list[JobListOut]:
    """The fleet job board (console): recent jobs, newest first, with network label + status."""
    return [JobListOut(**row) for row in list_jobs(session)]


@app.post("/networks/{network_id}/enqueue", response_model=JobListOut)
def post_enqueue(
    network_id: int, data: EnqueueIn, session: Session = Depends(get_session)
) -> JobListOut:
    """Queue one job for this network on demand from the console — "Crawl now" (auto/full) or
    "Discover roots" (discover). Returns the queued job so the board can show it immediately."""
    network = session.get(Network, network_id)
    if network is None:
        raise HTTPException(status_code=404, detail="network not found")
    if data.kind not in ("auto", "full", "discover"):
        raise HTTPException(status_code=400, detail="kind must be auto, full, or discover")
    # If a root is named for a crawl, it must be one of this network's entry points (or its primary
    # root) — don't let the console dispatch a crawl of a code that isn't part of the operator.
    if data.kind != "discover" and data.root_code is not None:
        valid = {ep.code for ep in network.entry_points} | {network.root_code}
        if data.root_code not in valid:
            raise HTTPException(
                status_code=400, detail="root_code is not an entry point of this network"
            )
    job = enqueue_one(session, network, data.kind, data.root_code)
    row = next(r for r in list_jobs(session) if r["id"] == job.id)
    return JobListOut(**row)


# ---- M7 watchlists: subscribe to changes on a path ----------------------------------------


@app.post("/watchlists", response_model=WatchlistOut)
def post_watchlist(data: WatchlistIn, session: Session = Depends(get_session)) -> WatchlistOut:
    """Subscribe: notify me when anything under path_prefix on this network changes (M7)."""
    if session.get(Network, data.network_id) is None:
        raise HTTPException(status_code=404, detail="network not found")
    if not data.webhook_url and not data.email:
        raise HTTPException(status_code=400, detail="a webhook_url or email is required")
    w = Watchlist(
        network_id=data.network_id,
        label=data.label,
        path_prefix=data.path_prefix,
        webhook_url=data.webhook_url,
        email=data.email,
    )
    session.add(w)
    session.commit()
    return WatchlistOut(
        id=w.id,
        network_id=w.network_id,
        label=w.label,
        path_prefix=w.path_prefix,
        webhook_url=w.webhook_url,
        email=w.email,
        active=w.active,
    )


@app.get("/watchlists", response_model=list[WatchlistOut])
def get_watchlists(
    network_id: int | None = Query(default=None), session: Session = Depends(get_session)
) -> list[WatchlistOut]:
    stmt = select(Watchlist).order_by(Watchlist.id.desc())
    if network_id is not None:
        stmt = stmt.where(Watchlist.network_id == network_id)
    return [
        WatchlistOut(
            id=w.id,
            network_id=w.network_id,
            label=w.label,
            path_prefix=w.path_prefix,
            webhook_url=w.webhook_url,
            email=w.email,
            active=w.active,
        )
        for w in session.scalars(stmt).all()
    ]


@app.delete("/watchlists/{watchlist_id}")
def delete_watchlist(watchlist_id: int, session: Session = Depends(get_session)) -> dict[str, bool]:
    w = session.get(Watchlist, watchlist_id)
    if w is None:
        raise HTTPException(status_code=404, detail="watchlist not found")
    w.active = False
    session.commit()
    return {"active": w.active}

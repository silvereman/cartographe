"""M6 control plane — the backend drives a fleet of firmware-grade crawler phones.

Design (docs/ROADMAP.md M6): the device is dumb and never touched after install; every decision
lives here. A device registers, leases the next job, runs the CrawlConfig JSON verbatim, uploads
its result, and reports failures. Jobs use **lease semantics = peek-then-pop at fleet level**: a
job only leaves the queue (`uploaded`) once its result is ingested; a dead device's lease expires
and the scheduler re-issues the job. That mirrors the on-device frontier's peek-then-pop — work is
retried, never silently skipped.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Crawl, Device, EntryPoint, Job, Network

# How long a leased job is a device's before the lease is considered dead and re-issuable. A full
# overnight crawl is minutes, not hours; 45 min is comfortably longer than any real run plus retry
# settle, and short enough that a phone that died in a drawer frees its job by morning.
LEASE_TTL = timedelta(minutes=45)
# How often to re-sweep a network's entry points. A sweep is ~30 min and carrier-sensitive
# (docs/ENTRYPOINT_DISCOVERY.md §5), so it runs WEEKLY, not nightly — deep crawls of the known
# roots run nightly. A new root appearing between sweeps is caught at the next sweep.
DISCOVERY_INTERVAL = timedelta(days=7)
# A device silent longer than this in the fleet view is "stale" (probably dead/asleep). Not a hard
# rule the backend acts on — just what the health view colours red.
STALE_AFTER = timedelta(minutes=30)


def _now() -> datetime:
    return datetime.now(UTC)


def register_device(
    session: Session,
    *,
    device_uid: str,
    label: str | None,
    app_version: str | None,
    operators: str | None,
    battery_pct: int | None,
    charging: bool | None,
) -> Device:
    """Upsert a device on its stable install id. Called on every poll — cheap and idempotent."""
    device = session.scalar(select(Device).where(Device.device_uid == device_uid))
    if device is None:
        device = Device(device_uid=device_uid)
        session.add(device)
    device.label = label if label is not None else device.label
    device.app_version = app_version
    device.operators = operators
    device.battery_pct = battery_pct
    device.charging = charging
    device.last_seen_at = _now()
    session.commit()
    return device


def _reclaim_expired_leases(session: Session) -> None:
    """Any job leased past its TTL with no result is presumed dead — return it to `queued` so it
    can be re-issued. This is the fleet-level 'crash resumes, never skips' guarantee."""
    now = _now()
    stale = session.scalars(
        select(Job).where(
            Job.status.in_(("leased", "running")),
            Job.lease_expires_at.is_not(None),
            Job.lease_expires_at < now,
        )
    ).all()
    for job in stale:
        job.status = "queued"
        job.device_id = None
        job.lease_expires_at = None
    if stale:
        session.flush()


def lease_next_job(session: Session, device: Device) -> Job | None:
    """Atomically hand this device its next job. Returns None if the device is paused (kill
    switch) or nothing is queued. Prefers a job already assigned to this device, else any
    unassigned queued job. Sets the lease so a crash frees the work after LEASE_TTL."""
    if device.paused:
        return None

    _reclaim_expired_leases(session)

    # SELECT ... FOR UPDATE SKIP LOCKED so two devices polling at once never grab the same job.
    job = session.scalars(
        select(Job)
        .where(
            Job.status == "queued",
            (Job.device_id == device.id) | (Job.device_id.is_(None)),
        )
        .order_by((Job.device_id == device.id).desc(), Job.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()
    if job is None:
        return None

    job.status = "leased"
    job.device_id = device.id
    job.attempts += 1
    job.lease_expires_at = _now() + LEASE_TTL
    session.commit()
    return job


def report_job_outcome(session: Session, job: Job, reason: str | None) -> None:
    """The device could not finish this job. Mark it failed with a structured reason; the
    scheduler decides whether to re-enqueue on the next tick (attempts is capped there)."""
    job.status = "failed"
    job.fail_reason = reason
    job.lease_expires_at = None
    session.commit()


def apply_cancel_flag(session: Session, job_id: int | None) -> bool:
    """Whether a running job has been cancelled (kill switch). The device checks this on every
    heartbeat and aborts promptly. Returns False when there's no such job."""
    if job_id is None:
        return False
    job = session.get(Job, job_id)
    return bool(job and job.cancelled)


# ---- scheduler -----------------------------------------------------------------------------

MAX_ATTEMPTS = 3


def _latest_crawl(session: Session, network_id: int) -> Crawl | None:
    return session.scalar(
        select(Crawl).where(Crawl.network_id == network_id).order_by(Crawl.id.desc()).limit(1)
    )


def _base_config(network: Network, root_code: str) -> dict[str, Any]:
    return {
        "rootCode": root_code,
        "operator": network.operator,
        "networkName": network.name,
        "country": network.country,
        "simSlot": 0,
    }


def discovery_config(network: Network) -> dict[str, Any]:
    """The CrawlConfig for a `discover` job — a depth-1 sweep of the operator's root space
    (docs/ENTRYPOINT_DISCOVERY.md). rootCode carries the primary root just to identify the network;
    the device sweeps its own seed/spec candidate list, it doesn't crawl this root."""
    return {**_base_config(network, network.root_code), "kind": "discover"}


def _discovery_due(session: Session, network: Network) -> bool:
    """True if this network was never swept, or its last sweep is older than DISCOVERY_INTERVAL.
    Uses the freshest EntryPoint.last_verified_at as the "last swept" marker (a backfilled primary
    root has no discovered_state_hash, so a network with only that has effectively never swept)."""
    last_swept = session.scalar(
        select(func.max(EntryPoint.last_verified_at)).where(
            EntryPoint.network_id == network.id,
            EntryPoint.discovered_state_hash.isnot(None),  # only real sweeps count
        )
    )
    if last_swept is None:
        return True
    return _now() - last_swept >= DISCOVERY_INTERVAL


def deep_crawl_roots(session: Session, network: Network) -> list[str]:
    """The codes the nightly deep crawl should walk — every canonical, deep-crawlable EntryPoint.
    Falls back to the network's primary root_code if the set is somehow empty (belt-and-braces; the
    backfill guarantees at least one)."""
    codes = list(
        session.scalars(
            select(EntryPoint.code).where(
                EntryPoint.network_id == network.id,
                EntryPoint.alias_of.is_(None),
                EntryPoint.is_deep_crawled.is_(True),
            )
        ).all()
    )
    return codes or [network.root_code]


def decide_kind_and_config(
    session: Session, network: Network, device: Device, root_code: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Server-side full-vs-patch decision (docs/ROADMAP.md M6). Patch is cheaper — re-dial only
    what the last pass left unresolved — but it needs a previous complete crawl to copy forward
    from. So: first crawl or last crawl not complete -> full; otherwise -> patch seeded with the
    unresolved paths, falling back to full if there's nothing to patch.

    [root_code] picks which of the network's entry points to crawl (defaults to the primary root).
    The full/patch decision is per-ROOT: a patch's seed paths are filtered to those under this root
    (a path starts with its rootCode, e.g. "*555#>3"), so fanning out over N roots doesn't make
    each root's patch job re-dial every OTHER root's paths (redundant + wrong attribution).

    Returns (kind, config_json). config_json is the CrawlConfig the device runs verbatim.
    """
    this_root = root_code or network.root_code
    base: dict[str, Any] = _base_config(network, this_root)

    last = _latest_crawl(session, network.id)
    if last is None or last.status != "complete":
        return "full", {**base, "kind": "full"}

    # Paths the last complete crawl still had unresolved — a patch re-dials exactly those, scoped to
    # THIS root (path == rootCode, or path startswith rootCode + ">").
    from app.models import Node, StateContent  # local import to avoid a cycle at module load

    unresolved_paths = [
        p
        for p in session.scalars(
            select(Node.path)
            .join(StateContent, Node.state_content_id == StateContent.id)
            .where(
                Node.crawl_id == last.id,
                StateContent.kind.in_(("UNKNOWN", "PENDING_AI")),
            )
            .distinct()
        ).all()
        if p == this_root or p.startswith(this_root + ">")
    ]
    if not unresolved_paths:
        # A clean complete tree (this root): a light re-verification full walk keeps freshness.
        return "full", {**base, "kind": "full"}
    return "patch", {**base, "kind": "patch", "seedPaths": unresolved_paths}


def enqueue_nightly_jobs(session: Session) -> dict[str, int]:
    """Enqueue one job per (network, active device) that doesn't already have live work. Idempotent
    within a tick: a network already has a queued/leased job -> skip (don't pile up). Also re-queues
    failed jobs under the attempt cap. Meant to be called by a nightly cron (or the /schedule/tick
    endpoint) — see docs/ROADMAP.md M6.
    """
    networks = session.scalars(select(Network)).all()
    devices = session.scalars(select(Device).where(Device.paused.is_(False))).all()
    if not devices:
        return {"enqueued": 0, "networks": len(networks), "devices": 0}

    # Re-queue recoverable failures first so they don't need a fresh enqueue.
    requeued = 0
    for job in session.scalars(select(Job).where(Job.status == "failed")).all():
        if job.attempts < MAX_ATTEMPTS:
            job.status = "queued"
            job.device_id = None
            job.lease_expires_at = None
            requeued += 1

    # A network's live jobs, grouped by what they target, so we don't pile up duplicate work. A
    # discover job is deduped by kind; a crawl job by its rootCode (each root is its own job).
    def live_jobs(network_id: int) -> list[Job]:
        return list(
            session.scalars(
                select(Job).where(
                    Job.network_id == network_id,
                    Job.status.in_(("queued", "leased", "running")),
                )
            ).all()
        )

    enqueued = 0
    discovers = 0
    for network in networks:
        live = live_jobs(network.id)
        live_kinds = {j.kind for j in live}
        live_roots = {
            j.config.get("rootCode") for j in live if j.kind in ("full", "patch")
        }

        # Nightly deep crawls FIRST, fanned out over EVERY deep-crawlable entry point (not just the
        # primary root). Enqueued ahead of the weekly sweep so tonight's freshness crawl leases
        # before the ~30-min discovery sweep (jobs lease by ascending id). A root already carrying
        # live work is skipped (dedup by rootCode).
        for root_code in deep_crawl_roots(session, network):
            if root_code in live_roots:
                continue
            kind, config = decide_kind_and_config(session, network, devices[0], root_code)
            session.add(Job(network_id=network.id, kind=kind, config=config, status="queued"))
            live_roots.add(root_code)  # don't enqueue the same root twice within a tick
            enqueued += 1

        # Weekly entry-point sweep — find the operator's root set (docs/ENTRYPOINT_DISCOVERY.md).
        # Only one discover in flight at a time, and only when a sweep is actually due.
        if "discover" not in live_kinds and _discovery_due(session, network):
            session.add(
                Job(
                    network_id=network.id,
                    kind="discover",
                    config=discovery_config(network),
                    status="queued",
                )
            )
            discovers += 1

    session.commit()
    return {
        "enqueued": enqueued,
        "discovers": discovers,
        "requeued": requeued,
        "networks": len(networks),
        "devices": len(devices),
    }


def enqueue_one(
    session: Session, network: Network, kind: str, root_code: str | None = None
) -> Job:
    """Queue a single job for one network on demand (console "crawl now" / "discover roots").

    kind:
      - "discover" → an entry-point sweep (root-agnostic);
      - "full"     → force a full walk of [root_code] (or the primary root);
      - "auto"     → the server-side full-vs-patch decision for [root_code] (or the primary root).

    [root_code] picks which entry point to crawl — an operator has several. Dedup is per-root: a
    live crawl of THIS root returns that job; another root can still be queued independently.
    """
    if kind == "discover":
        live = session.scalar(
            select(Job).where(
                Job.network_id == network.id,
                Job.kind == "discover",
                Job.status.in_(("queued", "leased", "running")),
            )
        )
        if live is not None:
            return live
        job = Job(network_id=network.id, kind="discover", config=discovery_config(network),
                  status="queued")
        session.add(job)
        session.commit()
        return job

    target_root = root_code or network.root_code
    # Per-root dedup: is a crawl of THIS root already live?
    for j in session.scalars(
        select(Job).where(
            Job.network_id == network.id,
            Job.kind.in_(("full", "patch")),
            Job.status.in_(("queued", "leased", "running")),
        )
    ).all():
        if isinstance(j.config, dict) and j.config.get("rootCode") == target_root:
            return j

    # "full" and "auto" both go through decide_kind_and_config on the chosen root; "full" just
    # forces a full walk (ignores a patch suggestion).
    decided_kind, config = decide_kind_and_config(
        session, network, _any_device(session), target_root
    )
    if kind == "full":
        decided_kind, config = "full", {**config, "kind": "full"}
        config.pop("seedPaths", None)
    job = Job(network_id=network.id, kind=decided_kind, config=config, status="queued")
    session.add(job)
    session.commit()
    return job


def _any_device(session: Session) -> Device:
    """A device row for decide_kind_and_config's signature (it doesn't use device-specific state
    for the primary-root decision). Falls back to a detached stub if the fleet is empty."""
    dev = session.scalars(select(Device).limit(1)).first()
    return dev if dev is not None else Device(device_uid="_")


def list_jobs(session: Session, limit: int = 50) -> list[dict[str, Any]]:
    """The fleet job board: recent jobs with their network label + root, newest first."""
    rows = session.scalars(select(Job).order_by(Job.id.desc()).limit(limit)).all()
    nets = {n.id: n for n in session.scalars(select(Network)).all()}
    out: list[dict[str, Any]] = []
    for j in rows:
        net = nets.get(j.network_id)
        root = j.config.get("rootCode") if isinstance(j.config, dict) else None
        label = f"{net.operator} · {net.root_code}" if net else f"réseau {j.network_id}"
        out.append({
            "id": j.id,
            "network_id": j.network_id,
            "network_label": label,
            "kind": j.kind,
            "root_code": root,
            "status": j.status,
            "device_id": j.device_id,
            "attempts": j.attempts,
            "fail_reason": j.fail_reason,
            "crawl_id": j.crawl_id,
            "created_at": j.created_at.isoformat() if j.created_at else None,
            "updated_at": j.updated_at.isoformat() if j.updated_at else None,
        })
    return out


# ---- fleet health --------------------------------------------------------------------------


def fleet_health(session: Session) -> list[dict[str, Any]]:
    """One row per device for the health view: is it alive, is it crawling, when did it last
    finish a complete crawl. Derived from the ledger, not a cached status."""
    now = _now()
    out: list[dict[str, Any]] = []
    for d in session.scalars(select(Device).order_by(Device.id)).all():
        active = session.scalar(
            select(Job.id)
            .where(Job.device_id == d.id, Job.status.in_(("leased", "running")))
            .order_by(Job.id.desc())
            .limit(1)
        )
        last_complete = session.scalar(
            select(Crawl.finished_at)
            .where(Crawl.device_id == d.device_uid, Crawl.status == "complete")
            .order_by(Crawl.id.desc())
            .limit(1)
        )
        seen = d.last_seen_at
        seconds_since = int((now - seen).total_seconds()) if seen else None
        out.append(
            {
                "id": d.id,
                "device_uid": d.device_uid,
                "label": d.label,
                "app_version": d.app_version,
                "operators": d.operators,
                "battery_pct": d.battery_pct,
                "charging": d.charging,
                "paused": d.paused,
                "last_seen_at": seen.isoformat() if seen else None,
                "seconds_since_seen": seconds_since,
                "active_job_id": active,
                "last_complete_crawl_at": last_complete.isoformat() if last_complete else None,
            }
        )
    return out

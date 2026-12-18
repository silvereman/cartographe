"""SQLAlchemy models — mirror docs/DATA_MODEL.md exactly. Change both together."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class Network(Base):
    """One operator's USSD service we map."""

    __tablename__ = "networks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    country: Mapped[str] = mapped_column(Text, default="BF")
    operator: Mapped[str] = mapped_column(Text)
    # The PRIMARY / display root — the code an operator is best known by and the crawl+diff still
    # key on (docs/DATA_MODEL.md, docs/ENTRYPOINT_DISCOVERY.md §6). Additional roots found by an
    # entry-point sweep live in `entry_points`, so one operator = one Network with many roots.
    root_code: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    crawls: Mapped[list[Crawl]] = relationship(back_populates="network")
    # passive_deletes: let Postgres cascade the rows (the self-FK below is ON DELETE CASCADE), not
    # SQLAlchemy deleting them one by one — which fails on the alias->canonical self-FK because it
    # can't guarantee it deletes an alias before the canonical it points at.
    entry_points: Mapped[list[EntryPoint]] = relationship(
        back_populates="network", cascade="all, delete-orphan", passive_deletes=True
    )


class EntryPoint(Base):
    """One USSD root code an operator exposes (docs/ENTRYPOINT_DISCOVERY.md).

    An operator spreads its services across MANY roots — Moov `*128#`/`*555#`/`*101#`/`*200#`,
    Orange dozens — so a Network owns a *set* of these, not one. A depth-1 discovery sweep dials
    the bounded `*1XX#`/`*2XX#` space, classifies each response (REAL_ROOT vs DEAD_CODE), and
    dedups by `discovered_state_hash`: two codes that land on the same menu collapse to one
    canonical root plus an alias (`alias_of` points at the canonical row). Only `is_deep_crawled`
    roots feed the deep tree crawler; aliases and dead codes don't.

    A NEW row appearing between two sweeps is itself a "what changed" signal (the operator launched
    a new service line) — the same monitoring value as a menu diff.
    """

    __tablename__ = "entry_points"
    __table_args__ = (UniqueConstraint("network_id", "code"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id", ondelete="CASCADE"))
    code: Mapped[str] = mapped_column(Text)  # e.g. "*555#"
    # Points at the canonical EntryPoint this code aliases (same menu, same state_hash). Null = this
    # IS a canonical root. Aliases are recorded, never deep-crawled (the canonical row covers them).
    # ON DELETE CASCADE so deleting a network (or a canonical root) also drops the aliases pointing
    # at it — else the self-FK blocks the network cascade (see the passive_deletes note above).
    alias_of: Mapped[int | None] = mapped_column(
        ForeignKey(
            "entry_points.id", use_alter=True, name="fk_entry_points_alias_of", ondelete="CASCADE"
        ),
        nullable=True,
    )
    # A canonical, live REAL_ROOT the deep crawler should walk. False for aliases and for roots that
    # are just a field prompt with no hint yet (docs/ENTRYPOINT_DISCOVERY.md §7).
    is_deep_crawled: Mapped[bool] = mapped_column(Boolean, default=True)
    # The masked state_hash of the screen this code first landed on — the dedup key that collapses
    # aliased codes onto one canonical root. Null for a backfilled row we never swept.
    discovered_state_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_seen_crawl_id: Mapped[int | None] = mapped_column(
        ForeignKey("crawls.id", use_alter=True, name="fk_entry_points_crawl_id"), nullable=True
    )
    # Freshness for the root set itself: when a sweep last re-observed this code as still live.
    last_verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    network: Mapped[Network] = relationship(back_populates="entry_points")


class Crawl(Base):
    """One crawl run = one snapshot of the whole tree."""

    __tablename__ = "crawls"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id"))
    device_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Which job produced this crawl (M6). Null for a hand-triggered / legacy upload.
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), nullable=True)
    sim_msisdn: Mapped[str | None] = mapped_column(Text, nullable=True)
    pass_number: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(Text, default="running")  # running|partial|complete|failed
    protocol_version: Mapped[int] = mapped_column(Integer, default=1)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    network: Mapped[Network] = relationship(back_populates="crawls")
    nodes: Mapped[list[Node]] = relationship(back_populates="crawl")
    edges: Mapped[list[Edge]] = relationship(back_populates="crawl")


class Device(Base):
    """A managed crawler phone in the fleet (M6). Install once, never touch — the backend
    drives it. Re-registers on every poll; we keep the latest self-reported state so the fleet
    health view can tell alive-and-charging from dead-in-a-drawer."""

    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    device_uid: Mapped[str] = mapped_column(Text, unique=True)  # stable install id from the app
    label: Mapped[str | None] = mapped_column(Text, nullable=True)  # human name, e.g. "A04e desk"
    app_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    operators: Mapped[str | None] = mapped_column(Text, nullable=True)  # CSV of detected SIM ops
    battery_pct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    charging: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)  # kill switch: skip job leasing
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Job(Base):
    """One unit of crawl work the backend issues to a device (M6).

    Lease semantics = peek-then-pop at fleet level (docs/ROADMAP.md M6): a job is `leased` when a
    device picks it up and only becomes `uploaded` once its result is ingested. If the device dies
    mid-crawl its lease expires (lease_expires_at passes) and the scheduler re-issues the job — so
    work is never silently dropped, mirroring the on-device frontier's peek-then-pop invariant.

    config is the CrawlConfig JSON the device runs verbatim (config-as-data): nothing crawl-specific
    is hardcoded in the APK. For a patch job, config carries the seed paths to re-dial.
    """

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id"))
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id"), nullable=True)
    kind: Mapped[str] = mapped_column(Text, default="full")  # full | patch
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)  # the CrawlConfig JSON, shipped verbatim
    # queued -> leased -> running -> uploaded ; or -> failed / cancelled
    status: Mapped[str] = mapped_column(Text, default="queued")
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)  # kill switch: device aborts
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    fail_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # use_alter breaks the crawls<->jobs FK cycle: Crawl.job_id -> jobs.id and Job.crawl_id ->
    # crawls.id would otherwise make create_all unable to order the tables. This side is added by
    # a later ALTER, so neither CREATE TABLE depends on the other.
    crawl_id: Mapped[int | None] = mapped_column(
        ForeignKey("crawls.id", use_alter=True, name="fk_jobs_crawl_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class StateContent(Base):
    """Screen content, stored once per unique (state_hash, screen_text) pair.

    state_hash (StateIdentity.hash) masks ALL amounts, including catalog prices — so the
    SAME state_hash can legitimately carry DIFFERENT screen_text over time (a promo price
    changed). Keying on the compound pair means a price change creates a new content
    variant instead of silently overwriting the old one; docs/DESIGN.md §10 calls this case
    "changed" and the future diff job needs both variants to compare against. The common
    case — re-observing a byte-identical screen on a later crawl — collapses to one row.
    """

    __tablename__ = "state_contents"
    __table_args__ = (UniqueConstraint("state_hash", "screen_text"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state_hash: Mapped[str] = mapped_column(Text, index=True)
    screen_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # REDACTED only
    kind: Mapped[str] = mapped_column(Text)
    is_terminal: Mapped[bool] = mapped_column(Boolean, default=False)
    screenshot_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_seen_crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Freshness (M7): the last time ANY crawl re-observed this exact content variant. The product
    # differentiator vs crowdsourced maps is a freshness guarantee — "verified within 24h" — so we
    # stamp this on every ingest that points a node at this content, including copied-forward rows.
    last_verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Node(Base):
    """A thin per-crawl pointer: which path, in which crawl, pointed at which content variant.

    kind/is_terminal/screenshot_url live on StateContent (content properties, not
    crawl-specific). `note` (e.g. "input_rejected") stays here — it describes THIS
    traversal's outcome at THIS path, not the screen's content. `copied_forward` marks a
    bridge row a patch crawl carried over unchanged from the network's previous crawl,
    rather than one this crawl actually re-dialed.
    """

    __tablename__ = "nodes"
    __table_args__ = (UniqueConstraint("crawl_id", "path"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id"))
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id"))
    path: Mapped[str] = mapped_column(Text)
    state_content_id: Mapped[int] = mapped_column(ForeignKey("state_contents.id"))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    copied_forward: Mapped[bool] = mapped_column(Boolean, default=False)

    crawl: Mapped[Crawl] = relationship(back_populates="nodes")
    state_content: Mapped[StateContent] = relationship()


class Edge(Base):
    """A traversal between two states within a crawl."""

    __tablename__ = "edges"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id"))
    from_path: Mapped[str] = mapped_column(Text)
    input: Mapped[str] = mapped_column(Text)
    to_state_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_loop: Mapped[bool] = mapped_column(Boolean, default=False)

    crawl: Mapped[Crawl] = relationship(back_populates="edges")


class Annotation(Base):
    """The cross-crawl AI cache. Keyed on state, not on a crawl, so it persists."""

    __tablename__ = "annotations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state_hash: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)  # type | stop
    dummy_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    then_: Mapped[str] = mapped_column("then_", Text)  # continue | terminal
    confidence: Mapped[float] = mapped_column()
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    protocol_version: Mapped[int] = mapped_column(Integer, default=1)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Diff(Base):
    """Computed delta between two COMPLETE snapshots of a network. The product."""

    __tablename__ = "diffs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id"))
    crawl_a: Mapped[int] = mapped_column(ForeignKey("crawls.id"))
    crawl_b: Mapped[int] = mapped_column(ForeignKey("crawls.id"))
    added: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    removed: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    changed: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    # M7: a human-readable French summary of this delta, generated once by a cached Haiku call.
    # Structure comes from the diff engine; meaning comes from this. Null until summarised.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EntryPointDiff(Base):
    """A change in a network's ROOT SET between two discovery sweeps (docs/ENTRYPOINT_DISCOVERY.md
    §6). A new root code appearing means the operator launched a new service line — the same
    "what changed" monitoring value as a menu diff, so it joins the same feed. `added`/`removed`
    are lists of `{code, is_alias}`. Only written when the set actually changed."""

    __tablename__ = "entry_point_diffs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id"))
    added: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    removed: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)  # French, human-readable
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Heartbeat(Base):
    """Overnight observability: progress pings from the crawler.

    crawl_id is nullable because a device now heartbeats DURING a job, before its crawl row
    exists (the crawl is created at upload). job_id ties those live pings to the job so the
    fleet health view can show a run in progress, not just finished runs.
    """

    __tablename__ = "heartbeats"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    crawl_id: Mapped[int | None] = mapped_column(ForeignKey("crawls.id"), nullable=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), nullable=True)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id"), nullable=True)
    nodes_done: Mapped[int | None] = mapped_column(Integer, nullable=True)
    frontier_left: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_screen_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Watchlist(Base):
    """A customer subscription (M7): notify me when anything under this path-prefix on this
    network changes. A diff entry whose path startswith path_prefix fires the webhook + email.
    An empty prefix watches the whole network."""

    __tablename__ = "watchlists"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    network_id: Mapped[int] = mapped_column(ForeignKey("networks.id"))
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    path_prefix: Mapped[str] = mapped_column(Text, default="")  # "" = whole network
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebhookDelivery(Base):
    """An outbox record for one alert fired at one watchlist for one diff (M7). Persisted so a
    delivery is attempted at-least-once and retried on failure, and so we never double-fire the
    same (watchlist, diff) pair — the feed is the product, a missed or duplicated alert is a bug."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (UniqueConstraint("watchlist_id", "diff_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    watchlist_id: Mapped[int] = mapped_column(ForeignKey("watchlists.id"))
    diff_id: Mapped[int] = mapped_column(ForeignKey("diffs.id"))
    status: Mapped[str] = mapped_column(Text, default="pending")  # pending | sent | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

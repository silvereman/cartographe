"""Request/response schemas — the upload contract with the Android crawler.

Mirrors the on-device CrawlResult (nodes + edges) plus the run metadata the app knows.
`screen_text` is expected already REDACTED on the device (docs/SAFETY.md §5).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class NodeIn(BaseModel):
    path: str
    state_hash: str
    redacted_text: str = ""
    kind: str
    note: str | None = None


class EdgeIn(BaseModel):
    from_path: str
    input: str
    to_state_hash: str | None = None
    is_loop: bool = False


class HeartbeatIn(BaseModel):
    nodes_done: int | None = None
    frontier_left: int | None = None
    last_screen_kind: str | None = None


class CrawlIn(BaseModel):
    """One uploaded crawl snapshot."""

    operator: str = Field(examples=["Moov"])
    network_name: str = Field(examples=["Moov Money BF"])
    root_code: str = Field(examples=["*128#"])
    country: str = "BF"
    device_id: str | None = None
    job_id: int | None = None  # M6: ties the upload back to the issued job (marks it uploaded)
    sim_msisdn: str | None = None
    pass_number: int = 1
    # True for a patch crawl (only flagged paths re-dialed): ingest copies forward every
    # untouched path from the network's previous crawl instead of treating this upload as
    # the whole tree. Default False preserves every existing/full-walk upload unchanged.
    is_patch: bool = False
    nodes: list[NodeIn]
    edges: list[EdgeIn] = []
    heartbeats: list[HeartbeatIn] = []


class CrawlOut(BaseModel):
    id: int
    network_id: int
    status: str
    node_count: int
    edge_count: int


class NodeOut(BaseModel):
    path: str
    state_hash: str
    kind: str
    is_terminal: bool
    note: str | None
    screen_text: str | None


class TreeOut(BaseModel):
    crawl_id: int
    status: str
    nodes: list[NodeOut]
    edges: list[EdgeIn]


class AnnotationOut(BaseModel):
    """A cached AI verdict for a state_hash — what the device pulls before a crawl so it can
    resolve a previously-UNKNOWN screen deterministically (docs/AI_ANNOTATION_PROTOCOL.md)."""

    state_hash: str
    kind: str
    action: str
    dummy_kind: str | None
    then: str
    confidence: float


class DiffNodeOut(BaseModel):
    """One node as it appears in an added/removed list, or one side of a changed pair."""

    path: str
    kind: str
    state_hash: str
    screen_text: str | None


class DiffChangedOut(BaseModel):
    path: str
    before: DiffNodeOut
    after: DiffNodeOut


class DiffOut(BaseModel):
    """The delta between two COMPLETE snapshots of a network — docs/DESIGN.md §10."""

    id: int
    network_id: int
    crawl_a: int
    crawl_b: int
    added: list[DiffNodeOut]
    removed: list[DiffNodeOut]
    changed: list[DiffChangedOut]
    summary: str | None = None
    created_at: str


# ---- M6 control plane: devices + jobs ------------------------------------------------------


class DeviceRegisterIn(BaseModel):
    """A device announcing itself on each poll (M6). Cheap and idempotent — upsert on device_uid."""

    device_uid: str
    label: str | None = None
    app_version: str | None = None
    operators: str | None = None  # CSV of SIM operators the device detected
    battery_pct: int | None = None
    charging: bool | None = None


class JobOut(BaseModel):
    """A leased job the device runs verbatim (config-as-data). `config` is the CrawlConfig JSON."""

    id: int
    network_id: int
    kind: str  # full | patch | discover
    config: dict[str, Any]


class JobListOut(BaseModel):
    """One row of the fleet job board (console tracking) — status + timing + which network/root."""

    id: int
    network_id: int
    network_label: str  # "Moov · *555#"
    kind: str
    root_code: str | None  # from config.rootCode, for display
    status: str  # queued | leased | running | uploaded | failed | cancelled
    device_id: int | None
    attempts: int
    fail_reason: str | None
    crawl_id: int | None
    created_at: str | None
    updated_at: str | None


class EnqueueIn(BaseModel):
    """Queue one job for a network on demand from the console. `auto` uses the server-side
    full-vs-patch decision; `discover` forces an entry-point sweep; `full` forces a full walk.

    `root_code` picks WHICH of the network's entry points to crawl (an operator has several — the
    console shows one button per root). Ignored for `discover` (a sweep isn't root-specific). None
    defaults to the network's primary root."""

    kind: str = "auto"  # auto | full | discover
    root_code: str | None = None


class DeviceHeartbeatIn(BaseModel):
    """A live progress ping during a running job. The reply carries `cancelled` so the device
    aborts promptly when an operator flips the kill switch."""

    job_id: int | None = None
    nodes_done: int | None = None
    frontier_left: int | None = None
    last_screen_kind: str | None = None


class JobOutcomeIn(BaseModel):
    """The device reporting a job it could NOT complete (a completed job is reported by the crawl
    upload carrying job_id). reason is a structured, PII-free failure string."""

    reason: str | None = None


class DeviceOut(BaseModel):
    """One row of the fleet health view."""

    id: int
    device_uid: str
    label: str | None
    app_version: str | None
    operators: str | None
    battery_pct: int | None
    charging: bool | None
    paused: bool
    last_seen_at: str | None
    seconds_since_seen: int | None
    active_job_id: int | None
    last_complete_crawl_at: str | None


# ---- M7 watchlists -------------------------------------------------------------------------


class WatchlistIn(BaseModel):
    network_id: int
    label: str | None = None
    path_prefix: str = ""  # "" watches the whole network
    webhook_url: str | None = None
    email: str | None = None


class WatchlistOut(BaseModel):
    id: int
    network_id: int
    label: str | None
    path_prefix: str
    webhook_url: str | None
    email: str | None
    active: bool


class NetworkIn(BaseModel):
    """Onboard a network to crawl (M6). Registering it is what lets the scheduler enqueue jobs
    for it before any crawl exists — the first autonomous crawl needs a target."""

    name: str
    operator: str
    root_code: str
    country: str = "BF"


class EntryPointOut(BaseModel):
    """One USSD root an operator exposes (docs/ENTRYPOINT_DISCOVERY.md). `is_alias` is derived
    from alias_of so the UI can badge a code that just routes to another root's menu."""

    id: int
    code: str
    is_alias: bool
    alias_of_code: str | None  # the canonical code this one aliases, for display
    is_deep_crawled: bool
    last_verified_at: str | None


class NetworkOut(BaseModel):
    id: int
    name: str
    operator: str
    root_code: str
    country: str
    entry_points: list[EntryPointOut] = []


# ---- entry-point discovery (docs/ENTRYPOINT_DISCOVERY.md) ----------------------------------


class DiscoverRootIn(BaseModel):
    """One code an entry-point sweep landed on. `alias_of_code` is set (to a canonical code) when
    this code routes to the same menu as an already-found root (dedup by state_hash on device)."""

    code: str
    state_hash: str
    alias_of_code: str | None = None


class DiscoverIn(BaseModel):
    """An uploaded entry-point sweep for a network. Identifies the network by (operator, root_code,
    country) — the same key as a crawl upload — and carries the deduped root set."""

    operator: str = Field(examples=["Moov"])
    network_name: str = Field(examples=["Moov Money BF"])
    root_code: str = Field(examples=["*555#"])  # the primary/display root
    country: str = "BF"
    job_id: int | None = None
    roots: list[DiscoverRootIn] = []


class DiscoverOut(BaseModel):
    network_id: int
    canonical_count: int  # live, deep-crawlable roots
    alias_count: int
    added_codes: list[str]  # roots that are NEW since the last sweep (the "what changed" signal)


class EntryPointDiffOut(BaseModel):
    """One root-set change, for the "what changed" feed (docs/ENTRYPOINT_DISCOVERY.md §6)."""

    id: int
    network_id: int
    added: list[dict[str, object]]
    removed: list[dict[str, object]]
    summary: str | None
    created_at: str

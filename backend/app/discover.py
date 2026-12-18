"""Ingest an entry-point discovery sweep (docs/ENTRYPOINT_DISCOVERY.md).

A sweep is the depth-1 pass the device runs before deep-crawling: it dials the bounded USSD root
space and reports which codes are live, with aliased codes (two codes → one menu) already collapsed
on-device by state_hash. This module reconciles that root set into the network's EntryPoint rows:

  - upsert every reported code as an EntryPoint (canonical or alias);
  - a code that routes to another's menu becomes an alias (`alias_of` → the canonical row), never
    deep-crawled;
  - a code NEW since the last sweep is recorded as an EntryPointDiff — the "what changed" signal
    that the operator launched a new service line (same feed value as a menu diff, §6).

Reconciliation is idempotent: re-running the same sweep updates freshness and creates no diff.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EntryPoint, EntryPointDiff, Network
from app.schemas import DiscoverIn


@dataclass(frozen=True)
class DiscoverResult:
    network_id: int
    canonical_count: int
    alias_count: int
    added_codes: list[str]


def _get_or_create_network(session: Session, data: DiscoverIn) -> Network:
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
        session.flush()
    return network


def ingest_discovery(session: Session, data: DiscoverIn) -> DiscoverResult:
    network = _get_or_create_network(session, data)

    # The codes this network already knew about, before this sweep — anything reported now that
    # isn't in here is NEW (the "what changed" signal). A backfilled primary root counts as known.
    existing_eps = {
        ep.code: ep for ep in session.scalars(
            select(EntryPoint).where(EntryPoint.network_id == network.id)
        ).all()
    }
    known_before = set(existing_eps)

    # Two passes so an alias can resolve its canonical row regardless of report order: upsert every
    # canonical (non-alias) code first, then wire the aliases to them.
    canonicals = [r for r in data.roots if r.alias_of_code is None]
    aliases = [r for r in data.roots if r.alias_of_code is not None]

    verified_at = datetime.now(UTC)
    added_codes: list[str] = []

    def upsert(code: str, state_hash: str, alias_of_id: int | None, deep: bool) -> EntryPoint:
        ep = existing_eps.get(code)
        if ep is None:
            ep = EntryPoint(network_id=network.id, code=code)
            session.add(ep)
            existing_eps[code] = ep
            if code not in known_before:
                added_codes.append(code)
        ep.discovered_state_hash = state_hash
        ep.alias_of = alias_of_id
        ep.is_deep_crawled = deep
        ep.last_verified_at = verified_at
        return ep

    for r in canonicals:
        upsert(r.code, r.state_hash, alias_of_id=None, deep=True)
    session.flush()  # canonicals now have ids so aliases can point at them

    canonical_by_code = {r.code: existing_eps[r.code] for r in canonicals}
    for r in aliases:
        # aliases are filtered on alias_of_code is not None, so it's a str here.
        canonical = canonical_by_code.get(r.alias_of_code or "")
        if canonical is None:
            # The canonical wasn't in this sweep (partial sweep / stale alias target). Treat the
            # code as its own canonical rather than dropping it — better a redundant root than a
            # lost one; a later full sweep will re-alias it.
            upsert(r.code, r.state_hash, alias_of_id=None, deep=True)
        else:
            upsert(r.code, r.state_hash, alias_of_id=canonical.id, deep=False)

    # Record the root-set change as a feed signal, but only when something is genuinely new. We
    # don't emit "removed" here: a code missing from ONE sweep is more likely a transient dial
    # failure than a decommissioned service, and a false "removed" alert is worse than a missed one
    # (freshness is the product). Removals are left for a future confirmed-over-N-sweeps rule.
    if added_codes:
        session.add(
            EntryPointDiff(
                network_id=network.id,
                added=[
                    {"code": c, "is_alias": existing_eps[c].alias_of is not None}
                    for c in added_codes
                ],
                removed=[],
                summary=_summarize_added(network, added_codes),
            )
        )

    session.commit()

    all_eps = list(existing_eps.values())
    return DiscoverResult(
        network_id=network.id,
        canonical_count=sum(1 for ep in all_eps if ep.alias_of is None),
        alias_count=sum(1 for ep in all_eps if ep.alias_of is not None),
        added_codes=added_codes,
    )


def _summarize_added(network: Network, added_codes: list[str]) -> str:
    """A short French feed line — meaning, not just structure (mirrors the crawl diff summaries)."""
    codes = ", ".join(added_codes)
    if len(added_codes) == 1:
        return f"Nouveau code {codes} détecté sur {network.operator}"
    return f"{len(added_codes)} nouveaux codes détectés sur {network.operator} : {codes}"


def require_network_for_discovery(session: Session, data: DiscoverIn) -> None:
    """Guard used by the endpoint before ingest so a malformed payload 400s cleanly."""
    if not data.roots:
        raise HTTPException(
            status_code=400, detail="a discovery upload must carry at least one root"
        )

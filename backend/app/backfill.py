"""One-off, idempotent data backfills run at startup — the ORM-level companion to schema_sync.

schema_sync adds missing COLUMNS with raw DDL; this adds missing ROWS the new schema assumes.
Both run once per boot and must be safe to run on every boot (they no-op when already applied).

Currently: give every Network at least one canonical EntryPoint (docs/ENTRYPOINT_DISCOVERY.md).
The new model treats a network's roots as a set, so a network onboarded before entry-point
discovery existed — with only its `root_code` — needs that root promoted to a real EntryPoint
row, or the multi-root UI/scheduler would see an empty set.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EntryPoint, Network


def backfill_entry_points(session: Session) -> int:
    """Ensure every Network has a canonical EntryPoint for its primary root_code.

    Idempotent: a network that already owns an EntryPoint with that code is skipped, so this is
    safe to run on every startup. Returns the number of rows created (0 once fully applied).
    """
    networks = session.scalars(select(Network)).all()
    if not networks:
        return 0

    existing = {
        (ep.network_id, ep.code)
        for ep in session.scalars(select(EntryPoint)).all()
    }
    created = 0
    for net in networks:
        if (net.id, net.root_code) in existing:
            continue
        session.add(
            EntryPoint(
                network_id=net.id,
                code=net.root_code,
                alias_of=None,  # the primary root is canonical by definition
                is_deep_crawled=True,
                discovered_state_hash=None,  # never swept; unknown until a discovery run
            )
        )
        created += 1
    if created:
        session.commit()
    return created

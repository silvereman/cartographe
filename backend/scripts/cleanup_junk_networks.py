"""Collapse junk networks into their operator's real network (docs/ENTRYPOINT_DISCOVERY.md cleanup).

Before multi-root support, a multi-root operator was onboarded as SEVERAL Network rows (Moov's
*128# and *555# became two networks; typo/stray-comma onboards left 0-node junk rows). Now that
one operator = one Network with an EntryPoint set, those extra rows should collapse: each junk
network's code becomes an EntryPoint on the operator's primary (real) network, and the row is gone.

"Junk" here = a Network with ZERO crawls (never produced a map). The viewer already hides these;
this removes them from the DB and folds their root code into the surviving network's entry-point
set so no root is lost.

SAFETY: dry-run by default — prints what it WOULD do and changes nothing. Pass --apply to commit.
Never touches a network that has crawls. Run deliberately against a chosen DB; not run at startup.

    uv run python -m scripts.cleanup_junk_networks            # dry run (default)
    uv run python -m scripts.cleanup_junk_networks --apply    # actually delete + merge
"""

from __future__ import annotations

import sys

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import Crawl, EntryPoint, Network


def _crawl_count(session: Session, network_id: int) -> int:
    return session.scalar(
        select(func.count()).select_from(Crawl).where(Crawl.network_id == network_id)
    ) or 0


def find_junk(session: Session) -> list[tuple[Network, Network | None]]:
    """Networks with zero crawls, paired with the surviving (real) network of the same operator to
    merge their root into — or None when the operator has no real network to keep."""
    networks = session.scalars(select(Network).order_by(Network.id)).all()
    real_by_operator: dict[tuple[str, str], Network] = {}
    for n in networks:
        if _crawl_count(session, n.id) > 0:
            # First real network per (operator, country) is the survivor.
            real_by_operator.setdefault((n.operator, n.country), n)

    out: list[tuple[Network, Network | None]] = []
    for n in networks:
        if _crawl_count(session, n.id) > 0:
            continue  # has crawls -> real, never junk
        survivor = real_by_operator.get((n.operator, n.country))
        if survivor is not None and survivor.id == n.id:
            continue
        out.append((n, survivor))
    return out


def cleanup(session: Session, apply: bool) -> None:
    junk = find_junk(session)
    if not junk:
        print("No junk networks (every network has crawls). Nothing to do.")
        return

    for net, survivor in junk:
        label = f"#{net.id} {net.operator}/{net.root_code} ({net.country})"
        if survivor is None:
            print(f"SKIP {label}: no real network for this operator to merge into "
                  f"(delete by hand only if you're sure it's a typo).")
            continue
        # Fold the junk network's root into the survivor's entry-point set (if not already there).
        exists = session.scalar(
            select(EntryPoint).where(
                EntryPoint.network_id == survivor.id, EntryPoint.code == net.root_code
            )
        )
        action = "merge root into" if exists is None else "root already on"
        print(f"MERGE {label} -> #{survivor.id} {survivor.operator}/{survivor.root_code} "
              f"[{action} survivor]  then DELETE {label}")
        if apply:
            if exists is None:
                session.add(
                    EntryPoint(
                        network_id=survivor.id, code=net.root_code,
                        alias_of=None, is_deep_crawled=True,
                    )
                )
            # cascade drops the junk network's own entry_points (0-node, no crawls/nodes to orphan)
            session.delete(net)

    if apply:
        session.commit()
        print("\nApplied.")
    else:
        print("\nDry run — nothing changed. Re-run with --apply to commit.")


def main() -> None:
    apply = "--apply" in sys.argv
    with SessionLocal() as session:
        cleanup(session, apply)


if __name__ == "__main__":
    main()

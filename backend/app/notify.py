"""M7 — fan a computed Diff out to matching watchlists as webhook/email alerts.

A watchlist matches a diff when any changed/added/removed path startswith its path_prefix (empty
prefix = whole network). Delivery is recorded in the webhook_deliveries outbox so it's attempted
at-least-once, retried on failure, and never double-fired for the same (watchlist, diff) pair —
a missed or duplicated alert is a bug, the alert IS the product.

Webhooks POST the diff JSON. Email has no SMTP wired yet, so an email-only watchlist records the
delivery and logs it; swapping in a real sender later is one function.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from datetime import UTC
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Diff, Watchlist, WebhookDelivery

log = logging.getLogger("cartographe.notify")

_WEBHOOK_TIMEOUT = 10  # seconds


def _diff_paths(diff: Diff) -> list[str]:
    paths: list[str] = []
    for n in diff.added or []:
        paths.append(n["path"])
    for n in diff.removed or []:
        paths.append(n["path"])
    for c in diff.changed or []:
        paths.append(c["path"])
    return paths


def _matches(watchlist: Watchlist, paths: list[str]) -> bool:
    prefix = watchlist.path_prefix or ""
    if prefix == "":
        return bool(paths)  # whole-network watchlist fires on any change
    return any(p.startswith(prefix) for p in paths)


def _payload(diff: Diff, watchlist: Watchlist) -> dict[str, Any]:
    return {
        "event": "cartographe.diff",
        "network_id": diff.network_id,
        "diff_id": diff.id,
        "watchlist_id": watchlist.id,
        "watchlist_label": watchlist.label,
        "summary": diff.summary,
        "added": diff.added or [],
        "removed": diff.removed or [],
        "changed": diff.changed or [],
    }


def _post_webhook(url: str, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=_WEBHOOK_TIMEOUT) as resp:  # noqa: S310 — customer URL
        if resp.status >= 300:
            raise RuntimeError(f"webhook returned HTTP {resp.status}")


def _deliver(session: Session, watchlist: Watchlist, diff: Diff, delivery: WebhookDelivery) -> None:
    """Attempt one delivery, updating its outbox row. Never raises — a bad customer endpoint
    must not break ingest or the other watchlists' alerts."""
    payload = _payload(diff, watchlist)
    delivery.attempts += 1
    try:
        if watchlist.webhook_url:
            _post_webhook(watchlist.webhook_url, payload)
        if watchlist.email:
            # No SMTP wired yet — record intent so the delivery is auditable and swappable.
            log.info("email alert queued for %s: %s", watchlist.email, diff.summary)
        delivery.status = "sent"
        from datetime import datetime

        delivery.sent_at = datetime.now(UTC)
    except Exception as exc:  # noqa: BLE001 — capture per-delivery failure, keep going
        delivery.status = "failed"
        delivery.last_error = str(exc)[:500]
        log.warning("webhook delivery %s failed: %s", delivery.id, exc)


def fan_out_diff(session: Session, diff: Diff) -> int:
    """Fire alerts for every active watchlist matching this diff. Idempotent per (watchlist, diff):
    a delivery row already present is skipped (its unique constraint also protects us). Returns the
    number of deliveries attempted this call."""
    paths = _diff_paths(diff)
    if not paths:
        return 0

    watchlists = session.scalars(
        select(Watchlist).where(
            Watchlist.network_id == diff.network_id, Watchlist.active.is_(True)
        )
    ).all()

    attempted = 0
    for w in watchlists:
        if not _matches(w, paths):
            continue
        already = session.scalar(
            select(WebhookDelivery).where(
                WebhookDelivery.watchlist_id == w.id, WebhookDelivery.diff_id == diff.id
            )
        )
        if already is not None:
            continue
        delivery = WebhookDelivery(watchlist_id=w.id, diff_id=diff.id, status="pending")
        session.add(delivery)
        session.flush()  # assign id before we attempt + log
        _deliver(session, w, diff, delivery)
        attempted += 1

    session.commit()
    return attempted


def retry_failed_deliveries(session: Session, max_attempts: int = 5) -> int:
    """Re-attempt failed deliveries under the attempt cap (called by the schedule tick). Returns
    how many were retried."""
    pending = session.scalars(
        select(WebhookDelivery).where(
            WebhookDelivery.status == "failed", WebhookDelivery.attempts < max_attempts
        )
    ).all()
    for delivery in pending:
        watchlist = session.get(Watchlist, delivery.watchlist_id)
        diff = session.get(Diff, delivery.diff_id)
        if watchlist is None or diff is None:
            continue
        _deliver(session, watchlist, diff, delivery)
    session.commit()
    return len(pending)

"""M7 — a human-readable French summary of a diff. Structure comes from the diff engine, meaning
from one cheap Haiku call. French-first (docs/SAFETY.md / CLAUDE.md rule 9: the menus are French,
and so are the operators who read the feed).

Falls back to a deterministic templated summary when no ANTHROPIC_API_KEY is set or the model call
fails — so the feed always has *a* summary, tests run offline, and a bad key never breaks a diff.
"""

from __future__ import annotations

import os
from typing import Any

MODEL = "claude-haiku-4-5-20251001"

_SYSTEM = """Tu résumes en UNE phrase, en français, ce qui a changé dans l'arborescence USSD d'un \
opérateur mobile entre deux relevés. Sois concret et court (max ~30 mots). Mentionne les codes/\
options qui bougent (ex: "le dépôt est passé de l'option 3 à l'option 2", "nouveau forfait à \
l'option 4"). N'invente rien: appuie-toi uniquement sur les données fournies. Pas de préambule, \
juste la phrase."""


def _templated(network_name: str, delta: dict[str, list[dict[str, Any]]]) -> str:
    """Deterministic fallback — no model. Enough to be useful in the feed on its own."""
    n_add = len(delta.get("added", []))
    n_rem = len(delta.get("removed", []))
    n_chg = len(delta.get("changed", []))
    if not (n_add or n_rem or n_chg):
        return f"{network_name}: aucun changement détecté."
    parts: list[str] = []
    if n_add:
        parts.append(f"{n_add} ajout{'s' if n_add > 1 else ''}")
    if n_rem:
        parts.append(f"{n_rem} suppression{'s' if n_rem > 1 else ''}")
    if n_chg:
        parts.append(f"{n_chg} modification{'s' if n_chg > 1 else ''}")
    return f"{network_name}: " + ", ".join(parts) + "."


def summarize_diff(
    network_name: str,
    delta: dict[str, list[dict[str, Any]]],
    client: Any | None = None,
) -> str:
    """One French sentence describing the delta. Cached implicitly: called once per Diff row at
    creation, never per-read. `client` is injectable for tests."""
    if not (delta.get("added") or delta.get("removed") or delta.get("changed")):
        return _templated(network_name, delta)

    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return _templated(network_name, delta)
        try:
            from anthropic import Anthropic

            client = Anthropic()
        except Exception:  # noqa: BLE001 — SDK missing / bad env → deterministic fallback
            return _templated(network_name, delta)

    payload = {
        "network": network_name,
        "added": [{"path": n["path"], "kind": n["kind"]} for n in delta.get("added", [])],
        "removed": [{"path": n["path"], "kind": n["kind"]} for n in delta.get("removed", [])],
        "changed": [
            {
                "path": c["path"],
                "before": c["before"].get("screen_text"),
                "after": c["after"].get("screen_text"),
            }
            for c in delta.get("changed", [])
        ],
    }
    try:
        import json

        response: Any = client.messages.create(
            model=MODEL,
            max_tokens=200,
            system=_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        )
        text: str | None = None
        for block in response.content:
            if getattr(block, "type", None) == "text":
                text = str(block.text)
                break
        return text.strip() if text else _templated(network_name, delta)
    except Exception:  # noqa: BLE001 — never let summarisation break the diff; fall back
        return _templated(network_name, delta)

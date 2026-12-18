"""Server-side PIN/confirmation denylist — the AI safety override (docs/SAFETY.md §3).

Mirrors app/src/main/kotlin/.../ScreenClassifier.kt's Keywords.DEFAULT exactly. Kept as a
standalone module (no FastAPI/SQLAlchemy imports) so the annotation pass and any future caller
can re-check a screen without pulling in the rest of the app.

Whichever side flags a screen as a gate wins — the AI may downgrade risk, never authorise a PIN.
"""

from __future__ import annotations

PIN_KEYWORDS = ["code pin", "code secret", "code confidentiel", "votre pin", "mot de passe"]
CONFIRMATION_KEYWORDS = ["confirmer", "valider"]

_ACCENTS = "àâäáãéèêëíìîïóòôöõúùûüçñ"
_PLAIN = "aaaaaeeeeiiiiooooouuuucn"
_STRIP_TABLE = str.maketrans(_ACCENTS, _PLAIN)


def _normalize(text: str) -> str:
    return text.translate(_STRIP_TABLE).lower()


def is_gate(text: str) -> bool:
    """True if [text] matches the PIN or confirmation denylist (gate, never typed into)."""
    normalized = _normalize(text)
    return any(kw in normalized for kw in PIN_KEYWORDS) or any(
        kw in normalized for kw in CONFIRMATION_KEYWORDS
    )

"""Backend configuration, read from the environment."""

import os


def _normalize_pg_scheme(url: str) -> str:
    """Force the psycopg (v3) driver for any postgres scheme (psycopg2 is not installed)."""
    for prefix in (
        "postgresql+psycopg2://",
        "postgresql+psycopg://",
        "postgresql://",
        "postgres://",
    ):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def _resolve_database_url() -> str:
    """
    Prefer CARTOGRAPHE_DATABASE_URL; otherwise fall back to Railway's DATABASE_URL.

    Read straight from os.environ (not via pydantic BaseSettings) so the scheme normalisation
    below always applies — pydantic would auto-bind a raw DATABASE_URL and skip the rewrite.
    """
    url = os.environ.get("CARTOGRAPHE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        return "postgresql+psycopg://localhost/cartographe"
    return _normalize_pg_scheme(url)


class Settings:
    """Plain settings holder. Deliberately not pydantic BaseSettings for the DB URL (see above)."""

    database_url: str = _resolve_database_url()


settings = Settings()

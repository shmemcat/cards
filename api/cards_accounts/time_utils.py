"""Naive UTC clock helper compatible with existing SQLAlchemy DateTime columns."""

from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

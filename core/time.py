"""UTC timestamps stored as naive UTC values for existing SQLAlchemy schemas."""
from datetime import datetime, timezone


def utcnow() -> datetime:
    """Return current UTC as a naive datetime, without deprecated utcnow()."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

"""A session should outlast the work, and no longer than its ceiling.

Sessions used to expire a fixed 45 minutes after login and were never renewed,
so an hour at the desk ended in a forced re-login. Renewal slides the window
while the session is used, bounded by a ceiling measured from login so that a
stolen cookie cannot be kept alive forever simply by using it.
"""
from datetime import timedelta

from core.config import settings
from core.security import renew_session
from core.time import utcnow
from db.tenant_models import AuthSessionORM


class RecordingSession:
    """Stands in for the database; renew_session only adds and commits."""

    def __init__(self):
        self.commits = 0

    def add(self, _obj):
        pass

    def commit(self):
        self.commits += 1


def make_session(*, age: timedelta, expires_in: timedelta) -> AuthSessionORM:
    now = utcnow()
    return AuthSessionORM(
        id="s", token_hash="t", csrf_hash="c", tenant_id="demo", user_id=1,
        created_at=now - age, expires_at=now + expires_in,
    )


def test_a_session_in_use_is_pushed_forward():
    db = RecordingSession()
    session = make_session(age=timedelta(hours=1), expires_in=timedelta(minutes=5))
    before = session.expires_at

    renew_session(db, session)

    assert session.expires_at > before, "an active session was left to expire"
    assert db.commits == 1


def test_renewal_stops_at_the_ceiling():
    db = RecordingSession()
    almost_spent = timedelta(hours=settings.SESSION_MAX_HOURS) - timedelta(minutes=30)
    session = make_session(age=almost_spent, expires_in=timedelta(minutes=1))

    renew_session(db, session)

    ceiling = session.created_at + timedelta(hours=settings.SESSION_MAX_HOURS)
    assert session.expires_at <= ceiling, "activity pushed the session past its hard limit"


def test_a_session_at_its_ceiling_is_not_extended():
    db = RecordingSession()
    session = make_session(age=timedelta(hours=settings.SESSION_MAX_HOURS), expires_in=timedelta(minutes=1))
    before = session.expires_at

    renew_session(db, session)

    assert session.expires_at == before, "an expired-by-age session was revived"
    assert db.commits == 0


def test_a_freshly_renewed_session_is_not_written_again():
    """Every request would otherwise write to the database."""
    db = RecordingSession()
    session = make_session(age=timedelta(minutes=5),
                           expires_in=timedelta(minutes=settings.SESSION_IDLE_MINUTES))

    renew_session(db, session)

    assert db.commits == 0, "renewal wrote when it had nothing meaningful to add"


def test_the_idle_window_is_long_enough_to_work_in():
    assert settings.SESSION_IDLE_MINUTES >= 120, (
        "the idle window is short enough to interrupt ordinary work, which is "
        "the problem renewal exists to solve"
    )
    assert settings.SESSION_MAX_HOURS * 60 > settings.SESSION_IDLE_MINUTES, (
        "the ceiling must exceed the idle window or renewal can never slide"
    )

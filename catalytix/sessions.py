"""Server-side session records (3.6.0).

Up to 3.5.x a session lived only in Flask's signed session cookie: "Abmelden" removed it from the browser, but a copy
of the cookie (taken from a shared computer, a proxy log, malware …) stayed valid until the automatic sign-out. Now
every sign-in creates a row in user_sessions; the cookie carries a random token (SID_KEY) and the table only its
SHA-256 hash. A cookie whose record is gone is no longer signed in (load_user in __init__.py calls validate()).

Records end with: signing out, "Alle anderen Geräte abmelden", a password change, resetting 2FA, locking or retiring
an account (admin or AD sync), deleting it, restoring a backup, and the automatic sign-out. The session generation
(User.auth_epoch) stays the coarse switch that ends every session of an account at once.

Upgrade from 3.5.x: sessions from before have no record. Signing everybody out at once would be abrupt, so a session
without a token is accepted once and gets a new record (attach_legacy) – but only within LEGACY_WINDOW after the first
start of 3.6 (the session cookie itself expires after at most a week without being written anyway).

Several workers and SQLite/MySQL/PostgreSQL: everything is in the database. last_seen_at is written at most every
TOUCH_SECONDS, not on every request. Stale records (no activity for longer than the longest possible session) are
deleted daily (retention.run_daily → cleanup()).
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta
from typing import Any

from flask import g, session

from .logmark import personal
from .models import User, UserSession, db, get_setting, set_setting

log = logging.getLogger(__name__)

SID_KEY = "sid"
LEGACY_FLAG = "sid_legacy"              # this session was taken over from 3.5.x (attach_legacy)
TOUCH_SECONDS = 300                     # last_seen_at is written at most this often
MAX_IDLE = timedelta(hours=168)         # longest possible time without activity (autologout.MAX_HOURS)
LEGACY_SETTING = "session_records_since"
LEGACY_WINDOW = 168 * 3600              # seconds after the first start of 3.6 in which 3.5.x sessions are taken over
_G_KEY = "_catalytix_session_record"


def _hash(token: str) -> str:
    return hashlib.sha256(("catalytix-session:" + token).encode()).hexdigest()


def mark_upgrade() -> None:
    """At startup: remember since when sessions have records (start of the window for 3.5.x sessions)."""
    if not get_setting(LEGACY_SETTING):
        set_setting(LEGACY_SETTING, str(int(time.time())))
        db.session.commit()


def create(user: User) -> UserSession:
    """New record for a sign-in of this user (called on every login_user, see __init__.py). A record the session
    had before (e.g. step-up or "Alle anderen Geräte abmelden") is replaced – the token changes with every sign-in."""
    from . import netzone
    old = session.get(SID_KEY)
    if isinstance(old, str) and old:
        UserSession.query.filter(UserSession.token_hash == _hash(old)).delete(synchronize_session=False)
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    rec = UserSession(token_hash=_hash(token), user_id=user.id, created_at=now, last_seen_at=now,
                      internal=bool(netzone.is_internal()))
    db.session.add(rec)
    db.session.commit()
    session[SID_KEY] = token
    session.pop(LEGACY_FLAG, None)
    setattr(g, _G_KEY, rec)
    return rec


def _record_for(token: str) -> UserSession | None:
    rec: UserSession | None = UserSession.query.filter(UserSession.token_hash == _hash(token)).first()
    return rec


def validate(user: User) -> bool:
    """Is the session in the cookie (still) a valid session of this user?"""
    token = session.get(SID_KEY)
    if not isinstance(token, str) or not token:
        return attach_legacy(user)
    rec = _record_for(token)
    if rec is None or rec.user_id != user.id:
        return False
    if rec.last_seen_at is not None and rec.last_seen_at < datetime.now() - MAX_IDLE:
        db.session.delete(rec)       # longer unused than any session may be – the daily cleanup has not run yet
        db.session.commit()
        return False
    setattr(g, _G_KEY, rec)
    return True


def attach_legacy(user: User) -> bool:
    """A signed-in session without a token: from 3.5.x (or a sign-in whose record could not be written). Within the
    upgrade window it gets a record of its own (each copy of the old cookie would too, so signing out of such a
    session ends all sessions of the account); after the window it is no longer valid."""
    since = get_setting(LEGACY_SETTING)
    if not since:                 # normally set at startup (mark_upgrade); e.g. startup steps skipped
        mark_upgrade()
        since = get_setting(LEGACY_SETTING)
    if not since.isdigit() or time.time() - int(since) > LEGACY_WINDOW:
        return False
    try:
        create(user)
        # Copies of the old cookie (also without a token) would be taken over again on their next request – so
        # signing out of a taken-over session ends all sessions of the account (see end_current)
        session[LEGACY_FLAG] = True
    except Exception:  # noqa: BLE001 – e.g. database busy: accept this request, attach on the next one
        db.session.rollback()
        log.warning("Session record for %s could not be written – trying again on the next request",
                    personal(user.username))
        return True
    log.info("Session of %s from before 3.6 taken over (server-side record created)", personal(user.username))
    return True


def touch(now: datetime | None = None) -> None:
    """Record activity on the server – at most every TOUCH_SECONDS (no write on every request)."""
    rec: UserSession | None = g.get(_G_KEY)
    if rec is None:
        return
    now = now or datetime.now()
    if rec.last_seen_at is not None and (now - rec.last_seen_at).total_seconds() < TOUCH_SECONDS:
        return
    try:
        UserSession.query.filter(UserSession.id == rec.id).update({UserSession.last_seen_at: now},
                                                                 synchronize_session=False)
        db.session.commit()
    except Exception:  # noqa: BLE001 – only bookkeeping; never fail a request for it
        db.session.rollback()
        log.debug("last_seen_at of a session not written", exc_info=True)


def current_id() -> int | None:
    rec: UserSession | None = g.get(_G_KEY)
    return rec.id if rec is not None else None


def end_current() -> None:
    """Delete the record of this browser's session (signing out). For a session taken over from 3.5.x, end all
    sessions of the account: copies of the old cookie carry no token and would otherwise be taken over again."""
    if session.pop(LEGACY_FLAG, None):
        rec: UserSession | None = g.get(_G_KEY)
        user = db.session.get(User, rec.user_id) if rec is not None else None
        if user is not None:
            user.end_all_sessions()
            db.session.commit()
    token = session.pop(SID_KEY, None)
    if isinstance(token, str) and token:
        UserSession.query.filter(UserSession.token_hash == _hash(token)).delete(synchronize_session=False)
        db.session.commit()
    if hasattr(g, _G_KEY):
        delattr(g, _G_KEY)


def sign_out() -> None:
    """End this session completely: record, cookie contents and Flask-Login."""
    from flask_login import logout_user
    end_current()
    session.clear()     # first – logout_user() records in it that the remember cookie is to be deleted
    logout_user()


def end_one(user: User, record_id: int) -> bool:
    """Sign out one other session of this user (list on the security page)."""
    if record_id == current_id():
        return False
    n = UserSession.query.filter(UserSession.id == record_id, UserSession.user_id == user.id).delete(
        synchronize_session=False)
    db.session.commit()
    return bool(n)


def list_for(user: User) -> list[dict[str, Any]]:
    """The user's active sessions, newest activity first (security page)."""
    from . import autologout
    cur = current_id()
    now = datetime.now()
    rows = (UserSession.query.filter(UserSession.user_id == user.id)
            .order_by(UserSession.last_seen_at.desc(), UserSession.id.desc()).all())
    out: list[dict[str, Any]] = []
    for r in rows:
        # already signed out for inactivity (last_seen_at is written at most every TOUCH_SECONDS): not listed
        idle = timedelta(seconds=autologout.limit_seconds(user, bool(r.internal)) + TOUCH_SECONDS)
        if r.id != cur and r.last_seen_at is not None and r.last_seen_at < now - idle:
            continue
        out.append({"id": r.id, "created_at": r.created_at, "last_seen_at": r.last_seen_at,
                    "internal": bool(r.internal), "current": r.id == cur})
    return out


def cleanup(now: datetime | None = None) -> int:
    """Delete records that have been unused for longer than any session may last (daily)."""
    limit = (now or datetime.now()) - MAX_IDLE
    n: int = UserSession.query.filter(UserSession.last_seen_at < limit).delete(synchronize_session=False)
    db.session.commit()
    if n:
        log.info("%d expired session record(s) deleted", n)
    return n

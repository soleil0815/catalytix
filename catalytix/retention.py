"""Retention periods (GDPR: storage limitation, Art. 5(1)(e)).

Completed loans are deleted after the configured period (default 12 months after the return).
Only the count is kept per book (Book.archived_loans), so the statistics stay correct.
Mail log entries are deleted after the same period – except those for ongoing loans,
because that is how Catalytix knows how many overdue notices have already been sent.

Ongoing and overdue loans are never deleted.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select

from .models import Book, Loan, MailLog, db, get_int, set_setting

log = logging.getLogger(__name__)
BATCH = 500


def retention_months() -> int:
    return max(0, get_int("retention_months", 12))


def cutoff_date(now: datetime | None = None, months: int | None = None) -> datetime | None:
    months = retention_months() if months is None else months
    if months <= 0:
        return None
    return (now or datetime.now()) - timedelta(days=round(months * 365.25 / 12))


def archive_loans(loan_ids: list[int]) -> int:
    """Delete loans and count them per book. Expects only completed loans."""
    total = 0
    for i in range(0, len(loan_ids), BATCH):
        ids = loan_ids[i:i + BATCH]
        per_book = (db.session.query(Loan.book_id, func.count(Loan.id))
                    .filter(Loan.id.in_(ids), Loan.returned_at.isnot(None)).group_by(Loan.book_id).all())
        for book_id, n in per_book:
            db.session.query(Book).filter(Book.id == book_id).update(
                {Book.archived_loans: func.coalesce(Book.archived_loans, 0) + n}, synchronize_session=False)
        db.session.query(MailLog).filter(MailLog.loan_id.in_(ids)).update(
            {MailLog.loan_id: None}, synchronize_session=False)
        total += db.session.query(Loan).filter(Loan.id.in_(ids), Loan.returned_at.isnot(None)).delete(
            synchronize_session=False)
    return total


class OpenLoans(RuntimeError):
    """The account still has ongoing loans – it must not be deleted."""


def delete_user(user) -> list[int]:
    """Delete a user including completed loans (only counted per book, statistics remain).

    The caller checks beforehand that no loan is still ongoing; nothing is committed. Returns the books for which
    the account had open reservations – call reservations.promote_after_delete() after the commit so that a
    copy held for the account goes to the next people in the queue."""
    from sqlalchemy import update

    from .models import RES_READY, RES_WAITING, Reservation, User
    # Write lock before the check (like lock_book): in SQLite the no-op update starts the write transaction, so a
    # checkout running at the same moment waits instead of slipping a new loan in between check and delete
    db.session.execute(update(User).where(User.id == user.id).values(id=User.id)
                       .execution_options(synchronize_session=False))
    if db.session.get_bind().dialect.name != "sqlite":
        db.session.query(User.id).filter(User.id == user.id).with_for_update().first()
    # Check again in SQL (the caller's check used loans loaded earlier): an ongoing loan must never be deleted
    # together with the account – the book would then show as available although it is lent
    if db.session.query(Loan.id).filter(Loan.user_id == user.id, Loan.returned_at.is_(None)).first() is not None:
        raise OpenLoans(user.id)
    books = [b for (b,) in db.session.query(Reservation.book_id).filter(
        Reservation.user_id == user.id, Reservation.status.in_((RES_WAITING, RES_READY)))]
    ids = [i for (i,) in db.session.query(Loan.id).filter(Loan.user_id == user.id)]
    # E-mail log of this person (subjects contain book titles): deleting an account removes its history at once
    db.session.query(MailLog).filter((MailLog.user_id == user.id) | MailLog.loan_id.in_(ids)).delete(
        synchronize_session=False)
    archive_loans(ids)
    db.session.query(Loan).filter(Loan.user_id == user.id, Loan.returned_at.isnot(None)).delete(
        synchronize_session=False)
    # remove already loaded loans from the session – otherwise the ORM still wants to modify them on delete
    for obj in [o for o in db.session.identity_map.values() if isinstance(o, Loan) and o.id in set(ids)]:
        db.session.expunge(obj)
    db.session.expire(user, ["loans"])
    person = (user.username or "", user.email or "", user.ldap_dn or "")
    from .models import UserSession
    # sessions end with the account (also where the database does not cascade the foreign key)
    db.session.query(UserSession).filter(UserSession.user_id == user.id).delete(synchronize_session=False)
    db.session.delete(user)
    db.session.flush()
    from .diagnostics import prune_aliases
    prune_aliases([person])    # placeholders of the diagnostic package: forget the real name and address too
    return books


def run_retention(now: datetime | None = None) -> dict:
    """Apply retention periods. Returns {'loans': n, 'mails': m} or {'off': True}."""
    cutoff = cutoff_date(now)
    if cutoff is None:
        return {"off": True, "loans": 0, "mails": 0}
    old_ids = [i for (i,) in db.session.query(Loan.id).filter(Loan.returned_at.isnot(None),
                                                             Loan.returned_at < cutoff)]
    loans = archive_loans(old_ids)
    from .models import Reservation
    db.session.query(Reservation).filter(Reservation.closed_at.isnot(None), Reservation.closed_at < cutoff).delete(
        synchronize_session=False)    # completed reservations: only as long as loans
    active = select(Loan.id).where(Loan.returned_at.is_(None))
    mails = (db.session.query(MailLog)
             .filter(MailLog.created_at < cutoff,
                     (MailLog.loan_id.is_(None)) | (MailLog.loan_id.notin_(active)))
             .delete(synchronize_session=False))
    db.session.commit()
    if loans or mails:
        log.info("Retention: %d old loan(s) and %d mail log entries deleted", loans, mails)
    return {"loans": loans, "mails": mails}


def format_result(res: dict) -> str:
    if res.get("off"):
        return "Aufbewahrungsfrist ist ausgeschaltet."
    return f"Gelöscht: {res['loans']} alte Ausleihe(n), {res['mails']} Einträge im E-Mail-Protokoll"


def display_message(msg: str) -> str:
    """Stored result (German) in the current language."""
    import re
    from .i18n import _
    m = re.match(r"^Gelöscht: (\d+) alte Ausleihe\(n\), (\d+) Einträge im E-Mail-Protokoll$", msg)
    if m:
        return _("Gelöscht: {loans} alte Ausleihe(n), {mails} Einträge im E-Mail-Protokoll",
                 loans=m.group(1), mails=m.group(2))
    return _(msg)


def run_daily(now: datetime | None = None) -> dict | None:
    """Once a day (only once even with multiple server processes)."""
    from .mailer import _claim_today
    now = now or datetime.now()
    if not _claim_today(now.date().isoformat(), key="retention_last_run"):
        return None
    res = run_retention(now)
    from .diagnostics import prune_aliases
    prune_aliases()    # usernames of people who no longer exist (e.g. removed by an older version)
    db.session.commit()
    from . import sessions, twofa
    sessions.cleanup(now)              # session records unused for longer than any session may last
    twofa.cleanup_challenges(now)      # used WebAuthn challenges past their expiry
    set_setting("retention_last_result", f"{now:%d.%m.%Y %H:%M}: {format_result(res)}")
    db.session.commit()
    return res

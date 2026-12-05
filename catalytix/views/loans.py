"""Checkout, return, renewal and circulation desk."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import delete, func, or_, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import contains_eager

from .. import isbn as isbnlib
from ..i18n import _, format_day
from ..models import (RES_DONE, RES_READY, RES_WAITING, Book, Loan, Reservation, User, count_active_loans, db,
                      default_due_date, get_bool, get_int, get_setting, held_book_ids, lendable_books,
                      manageable_books_query)
from ..mailer import notify_loan, notify_return, send_manual_reminder
from .. import people, reservations
from . import get_by_id, librarian_required, parse_id, safe_next

bp = Blueprint("loans", __name__)
PER_PAGE = 50


def _back(default: str):
    return redirect(safe_next(request.form.get("next")) or default)


def lock_book(book_id: int) -> None:
    """Acquire a write lock on this book until the end of the transaction – before any check.

    The no-op update (setting a value to itself) starts the write transaction in SQLite
    (RESERVED lock: concurrent checkouts wait for each other) and locks the book row in
    MySQL/PostgreSQL; SELECT … FOR UPDATE additionally secures this there (SQLite ignores it)."""
    db.session.execute(update(Book).where(Book.id == book_id).values(updated_at=Book.updated_at)
                       .execution_options(synchronize_session=False))
    if db.session.get_bind().dialect.name != "sqlite":
        db.session.query(Book.id).filter(Book.id == book_id).with_for_update().first()


def lend_book(book: Book, borrower: User, due: date | None = None, note: str = "") -> tuple[bool, str]:
    """Central checkout logic including all checks."""
    if not book.lendable:
        return False, _("„{title}“ gehört zum Präsenzbestand (Gruppe „{group}“) und wird nicht verliehen.",
                        title=book.title, group=book.group.name)
    if not borrower.active:
        return False, _("{name} ist gesperrt.", name=borrower.name)
    if not borrower.can_borrow(book):
        grp = book.group.name if book.group else "–"
        return False, _("{name} gehört nicht zur Gruppe „{group}“ und darf dieses Buch nicht ausleihen.", name=borrower.name, group=grp)
    limit = get_int("max_loans", 0)
    try:
        lock_book(book.id)
        if limit and db.session.get_bind().dialect.name != "sqlite":
            # Per-person limit: also serialize concurrent loans of different books for the same person
            db.session.query(User.id).filter(User.id == borrower.id).with_for_update().first()
        # From here on count fresh from the database – concurrent requests wait until the commit.
        copies = db.session.query(Book.copies).filter(Book.id == book.id).scalar() or 0
        active = dict(db.session.query(Loan.user_id, func.count(Loan.id))
                      .filter(Loan.book_id == book.id, Loan.returned_at.is_(None)).group_by(Loan.user_id).all())
        if borrower.id in active:
            db.session.rollback()
            return False, _("{name} hat dieses Buch bereits ausgeliehen.", name=borrower.name)
        held = reservations.held_by_others(book.id, borrower.id)   # held for other people's reservations
        if sum(active.values()) + held >= copies:
            db.session.rollback()
            if held and sum(active.values()) < copies:
                return False, _("Das freie Exemplar ist für eine Vormerkung zurückgelegt.")
            return False, _("Kein Exemplar verfügbar.")
        # Don't skip the queue: a copy that just became free and is not yet held
        # (e.g. account with a reservation deleted) goes first to those waiting ahead of the person
        ahead = reservations.waiting_ahead(book.id, borrower.id)
        if ahead and copies - sum(active.values()) - held <= ahead:
            db.session.rollback()
            reservations.promote(book.id)        # hold the copy for those waiting and notify them
            return False, _("Das freie Exemplar steht zuerst den Personen zu, die das Buch vorgemerkt haben.")
        if limit and count_active_loans(borrower.id) >= limit:
            db.session.rollback()
            return False, _("{name} hat bereits die maximale Anzahl von {limit} Ausleihen.", name=borrower.name, limit=limit)
        loan = Loan(book_id=book.id, user_id=borrower.id, issued_by_id=current_user.id,
                    due_at=due or default_due_date(), note=note[:500])
        db.session.add(loan)
        reservations.fulfil_on_loan(book.id, borrower.id)   # own reservation is thereby fulfilled
        db.session.commit()
    except IntegrityError:   # unique index: the same person has just received the book
        db.session.rollback()
        return False, _("{name} hat dieses Buch bereits ausgeliehen.", name=borrower.name)
    except OperationalError:  # e.g. database locked for too long
        db.session.rollback()
        return False, _("Die Datenbank ist gerade beschäftigt. Bitte versuchen Sie es gleich noch einmal.")
    notify_loan(loan)
    return True, _("„{title}“ an {name} verliehen – fällig am {date}.", title=book.title, name=borrower.name,
                   date=format_day(loan.due_at))


def return_loan(loan: Loan) -> str:
    # Only check in if the loan is still open – two simultaneous returns (double click, two desks)
    # must neither overwrite the timestamp nor send two confirmations.
    res = db.session.execute(
        update(Loan).where(Loan.id == loan.id, Loan.returned_at.is_(None))
        .values(returned_at=datetime.now(), returned_by_id=current_user.id)
        .execution_options(synchronize_session=False))
    db.session.commit()
    db.session.refresh(loan)
    msg = _("„{title}“ von {name} zurückgenommen.", title=loan.book.title, name=loan.user.name)
    if res.rowcount == 1:
        notify_return(loan)
        readied = reservations.promote(loan.book_id)
        if readied and current_user.can_manage(loan.book):
            msg += " " + _("Bitte zurücklegen – vorgemerkt für {names}.", names=", ".join(f"{r.user.name} ({r.user.username})" for r in readied))
    return msg


@bp.route("/buecher/<int:book_id>/ausleihen", methods=["POST"])
@login_required
def borrow(book_id):
    book = get_by_id(Book, book_id) or abort(404)
    if not current_user.can_see(book, get_setting("catalog_visibility") == "all"):
        abort(404)   # like the book page: invisible books reveal neither title nor group here either
    target_id = parse_id(request.form.get("user_id"))
    target_name = (request.form.get("benutzer") or "").strip()[:200]
    due = None
    if target_name and target_name.lower() != current_user.username.lower():
        if not current_user.can_manage(book):
            abort(403)
        borrower = people.find(target_name)
        if borrower is None:
            flash(_("Benutzer „{query}“ nicht gefunden.", query=target_name), "error")
            return _back(url_for("books.detail", book_id=book.id))
    elif target_id and target_id != current_user.id:
        if not current_user.can_manage(book):
            abort(403)
        borrower = get_by_id(User, target_id) or abort(404)
    else:
        borrower = current_user
        if not get_bool("self_checkout") and not current_user.can_manage(book):
            abort(403)
    if current_user.can_manage(book) and request.form.get("due_at"):
        try:
            due = date.fromisoformat(request.form["due_at"])
        except ValueError:
            due = None
        if due is not None and not (date.today() <= due <= date.today() + timedelta(days=3650)):
            flash(_("Das Fälligkeitsdatum muss zwischen heute und in zehn Jahren liegen."), "error")
            return _back(url_for("books.detail", book_id=book.id))
    ok, msg, _person = people.lend_to(book, borrower, due, request.form.get("note", ""))
    flash(msg, "success" if ok else "error")
    return _back(url_for("books.detail", book_id=book.id))


@bp.route("/ausleihen/<int:loan_id>/rueckgabe", methods=["POST"])
@login_required
def give_back(loan_id):
    loan = get_by_id(Loan, loan_id) or abort(404)
    own = loan.user_id == current_user.id and get_bool("self_return")
    if not (own or current_user.can_manage(loan.book)):
        abort(403)
    if loan.returned_at:
        flash(_("Diese Ausleihe ist bereits abgeschlossen."), "info")
    else:
        flash(return_loan(loan), "success")
    return _back(url_for("loans.index"))


@bp.route("/ausleihen/<int:loan_id>/verlaengern", methods=["POST"])
@login_required
def extend(loan_id):
    loan = get_by_id(Loan, loan_id) or abort(404)
    manager = current_user.can_manage(loan.book)
    own = loan.user_id == current_user.id and get_bool("self_extend")
    if not (manager or own):
        abort(403)
    max_ext, days = get_int("max_extensions", 2), get_int("extension_days", 14)
    if not manager and reservations.enabled() and any(r.status == "waiting" for r in loan.book.reservations):
        msg = _("Dieses Buch ist vorgemerkt und kann deshalb nicht verlängert werden. Bitte geben Sie es bis zur "
                "Frist zurück.")
        flash(msg, "error")
        return _back(url_for("loans.index"))
    for _attempt in range(3):
        if loan.returned_at:
            flash(_("Diese Ausleihe ist bereits abgeschlossen."), "info")
            break
        if not manager and loan.extensions >= max_ext:
            flash(_("Die maximale Anzahl an Verlängerungen ist erreicht. Bitte wenden Sie sich an die Bibliothek."), "error")
            break
        old_ext = loan.extensions
        new_due = max(loan.due_at, date.today()) + timedelta(days=days)
        # Only apply if nobody else has renewed or returned it in the meantime
        res = db.session.execute(
            update(Loan).where(Loan.id == loan.id, Loan.returned_at.is_(None), Loan.extensions == old_ext)
            .values(extensions=Loan.extensions + 1, due_at=new_due, due_changed_at=datetime.now()).execution_options(synchronize_session=False))
        db.session.commit()
        if res.rowcount == 1:
            flash(_("Verlängert bis {date}.", date=format_day(new_due)), "success")
            break
        db.session.refresh(loan)   # concurrent change – check again against the new state
    return _back(url_for("loans.index"))


@bp.route("/buecher/<int:book_id>/vormerken", methods=["POST"])
@login_required
def reserve(book_id):
    book = get_by_id(Book, book_id) or abort(404)
    if not reservations.enabled():
        abort(404)
    if not current_user.can_see(book, get_setting("catalog_visibility") == "all"):
        abort(404)
    ok, msg = reservations.reserve(book, current_user)
    flash(msg, "success" if ok else "error")
    return _back(url_for("books.detail", book_id=book.id))


@bp.route("/vormerkungen/<int:res_id>/stornieren", methods=["POST"])
@login_required
def cancel_reservation(res_id):
    from ..models import Reservation
    res = get_by_id(Reservation, res_id) or abort(404)
    if res.user_id != current_user.id and not current_user.can_manage(res.book):
        abort(403)
    if reservations.cancel(res):
        if res.user_id == current_user.id:
            flash(_("Vormerkung für „{title}“ gelöscht.", title=res.book.title), "success")
        else:
            flash(_("Vormerkung von {name} für „{title}“ gelöscht.", name=res.user.name, title=res.book.title),
                  "success")
    return _back(url_for("books.detail", book_id=res.book_id))


@bp.route("/ausleihen/<int:loan_id>/erinnern", methods=["POST"])
@librarian_required
def remind(loan_id):
    loan = get_by_id(Loan, loan_id) or abort(404)
    if not current_user.can_manage(loan.book):
        abort(403)
    if loan.returned_at:
        flash(_("Diese Ausleihe ist bereits abgeschlossen."), "info")
        return _back(url_for("loans.index"))
    ok, msg = send_manual_reminder(loan)
    flash(_("Erinnerung an {email} gesendet.", email=loan.user.email) if ok
          else _("Keine Erinnerung gesendet: {reason}", reason=msg),
          "success" if ok else "error")
    return _back(url_for("loans.index"))


@bp.route("/ausleihen")
@login_required
def index():
    view = request.args.get("ansicht", "aktiv")
    q = (request.args.get("q") or "").strip()
    query = Loan.query.join(Book).join(User, Loan.user_id == User.id)
    if current_user.is_librarian and request.args.get("nur") != "meine":
        query = query.filter(Loan.book_id.in_(manageable_books_query(current_user).with_entities(Book.id)))
        scope = "alle"
    else:
        query = query.filter(Loan.user_id == current_user.id)
        scope = "meine"
    if view == "ueberfaellig":
        query = query.filter(Loan.returned_at.is_(None), Loan.due_at < date.today()).order_by(Loan.due_at)
    elif view == "verlauf":
        query = query.filter(Loan.returned_at.isnot(None)).order_by(Loan.returned_at.desc())
    else:
        view = "aktiv"
        query = query.filter(Loan.returned_at.is_(None)).order_by(Loan.due_at)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Book.title.ilike(like), Book.authors.ilike(like), Book.isbn.ilike(like),
                                 User.username.ilike(like), User.display_name.ilike(like)))
    total = query.order_by(None).count()
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(1, request.args.get("seite", 1, type=int)), pages)
    loans = (query.options(contains_eager(Loan.book), contains_eager(Loan.user))
             .order_by(Loan.id).offset((page - 1) * PER_PAGE).limit(PER_PAGE).all())
    from ..mailer import mail_active
    my_reservations = reservations.open_of(current_user) if scope == "meine" and reservations.enabled() else []
    return render_template("loans/index.html", loans=loans, view=view, q=q, scope=scope, mail_on=mail_active(),
                           my_reservations=my_reservations, positions={r.id: reservations.position(r)
                                                                       for r in my_reservations},
                           page=page, pages=pages, total=total,
                           self_return=get_bool("self_return"), self_extend=get_bool("self_extend"),
                           max_ext=get_int("max_extensions", 2))


# ---------------------------------------------------------------- Circulation desk

def _like_escape(text: str) -> str:
    """Treat % and _ in search terms literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _find_books(code: str, exact_only: bool = False):
    """Books for a code. exact_only: only call number, ISBN or "#number" – for the desk automation, which
    must never lend or check in based on an approximate match."""
    code = (code or "").strip()
    if not code:
        return []
    base = manageable_books_query(current_user)
    # Order: call number (exact, case-insensitive) → ISBN → "#12" as internal book number → title → author etc.
    # Pure digits are often call numbers or inventory numbers and are never interpreted as a book number.
    # SQLite's lower() only handles A–Z – hence the additional exact comparison (e.g. "Ü-12")
    found = base.filter(or_(Book.signature == code, func.lower(Book.signature) == code.lower())).limit(20).all()
    if found:
        return found
    clean = isbnlib.clean_isbn(code)
    if len(clean) in (10, 13):
        found = base.filter(Book.isbn.in_(isbnlib.search_forms(clean))).all()
        if found:
            return found
    if code.startswith("#") and parse_id(code[1:]):
        found = base.filter(Book.id == parse_id(code[1:])).all()
        if found:
            return found
    if exact_only:
        return []
    like = f"%{_like_escape(code)}%"
    found = base.filter(Book.title.ilike(like, escape="\\")).order_by(Book.title).limit(20).all()
    if not found:   # also author, subtitle and tags
        found = base.filter(or_(Book.authors.ilike(like, escape="\\"), Book.subtitle.ilike(like, escape="\\"),
                                Book.tags.ilike(like, escape="\\"))).order_by(Book.title).limit(20).all()
    return found


@bp.route("/theke", methods=["GET", "POST"])
@librarian_required
def desk():
    mode = request.values.get("modus", "ausleihe")
    code = (request.values.get("code") or "").strip()
    user_q = (request.values.get("benutzer") or "").strip()[:200]
    borrower = None      # User or people.Candidate (AD person, not yet created)
    hits: list[User] = []
    if user_q:
        borrower = people.find(user_q)
        if borrower is None:
            like = f"%{_like_escape(user_q)}%"
            hits = User.query.filter(User.active.is_(True),
                                     or_(User.display_name.ilike(like, escape="\\"),
                                         User.username.ilike(like, escape="\\"))).limit(2).all()
            borrower = hits[0] if len(hits) == 1 else None
        if borrower is None and len(hits) > 1:
            flash(_("Mehrere Personen passen zu „{query}“ – bitte aus der Liste auswählen.", query=user_q), "error")
        elif borrower is None:
            flash(_("Niemand gefunden zu „{query}“. Bitte Namen oder Benutzernamen prüfen.", query=user_q), "error")

    books, loans = [], []
    code_flashed = False
    if request.method == "POST":
        if mode == "rueckgabe" and request.form.get("loan_id"):
            loan = get_by_id(Loan, parse_id(request.form.get("loan_id")) or 0) or abort(404)
            if not current_user.can_manage(loan.book):
                abort(403)
            if loan.returned_at is None:
                _desk_return(loan)
            return redirect(url_for("loans.desk", modus="rueckgabe"))
        if mode == "ausleihe" and request.form.get("book_id") and borrower:
            book = get_by_id(Book, parse_id(request.form.get("book_id")) or 0) or abort(404)
            if not current_user.can_manage(book):
                abort(403)
            _desk_lend(book, borrower)
            return redirect(url_for("loans.desk", modus="ausleihe", benutzer=borrower.username))

    if code:
        books = _find_books(code)
        if mode == "ausleihe":   # Reference-only items are not even offered for lending at the desk
            present = [b for b in books if not b.lendable]
            books = [b for b in books if b.lendable]
            if present and not books:
                b = present[0]
                flash(_("„{title}“ gehört zum Präsenzbestand (Gruppe „{group}“) und wird nicht verliehen.",
                        title=b.title, group=b.group.name), "error")
                code_flashed = True
        auto = request.method == "POST" and request.values.get("auto") == "1"
        exact = _find_books(code, exact_only=True) if auto else []
        if mode == "rueckgabe":
            loans = [l for b in books for l in b.active_loans]
            exact_loans = [l for b in exact for l in b.active_loans]
            if auto and len(exact_loans) == 1:
                _desk_return(exact_loans[0])
                return redirect(url_for("loans.desk", modus="rueckgabe", auto="1"))
        elif mode == "ausleihe" and borrower and auto and len(exact) == 1:
            _desk_lend(exact[0], borrower)
            return redirect(url_for("loans.desk", modus="ausleihe", benutzer=borrower.username, auto="1"))
        if not books and not code_flashed:
            flash(_("Kein Buch zu „{code}“ gefunden.", code=code), "error")

    # Group librarians only see loans and groups they manage themselves
    managed = {g.id for g in current_user.manageable_groups()}
    managed_names = {g.name for g in current_user.manageable_groups()}
    if isinstance(borrower, people.Candidate):
        borrower_loans = []
        borrower_groups = [n for n in borrower.group_names if n in managed_names]
    else:
        borrower_loans = [l for l in borrower.active_loans if current_user.can_manage(l.book)] if borrower else []
        borrower_groups = [g.name for g in borrower.groups if g.id in managed] if borrower else []
    borrower_ready = []    # reservations held for the person – lend directly here
    if borrower is not None and not isinstance(borrower, people.Candidate) and reservations.enabled():
        borrower_ready = [r for r in reservations.ready_for(borrower) if current_user.can_manage(r.book)]
    return render_template("loans/desk.html", mode=mode, code=code, books=books, loans=loans, undo=_undo_offer(),
                           borrower=borrower, borrower_loans=borrower_loans, borrower_ready=borrower_ready,
                           is_candidate=isinstance(borrower, people.Candidate),
                           borrower_groups=borrower_groups,
                           user_q=user_q,
                           auto=request.form.get("auto", "") if request.method == "POST" else request.args.get("auto", "1"))


# ---------------------------------------------------------------- Undo at the desk
#
# After a lend or a return at the desk the success message offers "Rückgängig" – for the librarian who did it, within
# UNDO_MINUTES and only while nothing has happened to the loan or the copy since. Everything is checked again from the
# database under the book lock (lock_book), so two librarians or two tabs cannot get in each other's way. The session
# only remembers which message to show; it grants nothing.

UNDO_MINUTES = 10
UNDO_KINDS = ("ausleihe", "rueckgabe")
_RES_WINDOW = timedelta(minutes=2)    # the reservation fulfilled by a lend is closed in the same transaction


def _offer_undo_after(kind: str, loan: Loan | None, msg: str) -> None:
    """Desk success: show the message with an undo button (or as a plain toast if there is nothing to undo)."""
    if loan is None:
        session.pop("desk_undo", None)
        flash(msg, "success")
        return
    session["desk_undo"] = {"kind": kind, "loan": loan.id, "msg": msg}


def _desk_lend(book: Book, borrower) -> None:
    ok, msg, person = people.lend_to(book, borrower)
    if not ok:
        flash(msg, "error")
        return
    loan = None
    if person is not None:
        loan = (Loan.query.filter(Loan.book_id == book.id, Loan.user_id == person.id, Loan.returned_at.is_(None),
                                  Loan.issued_by_id == current_user.id).order_by(Loan.id.desc()).first())
    _offer_undo_after("ausleihe", loan, msg)


def _desk_return(loan: Loan) -> None:
    msg = return_loan(loan)          # refreshes the loan: returned_by shows whether this request checked it in
    mine = loan.returned_by_id == current_user.id and loan.returned_at is not None
    # copy already held for a reservation (promote in return_loan): undo would be refused – don't offer it
    readied = mine and db.session.query(Reservation.id).filter(Reservation.book_id == loan.book_id,
                                                               Reservation.ready_at >= loan.returned_at).first()
    _offer_undo_after("rueckgabe", loan if mine and not readied else None, msg)


def _within_window(when: datetime | None) -> bool:
    return when is not None and timedelta(0) <= datetime.now() - when <= timedelta(minutes=UNDO_MINUTES)


def _undo_offer() -> dict | None:
    """The last desk action of this session, if it can (probably) still be undone – checked for real on POST."""
    info = session.get("desk_undo")
    if not isinstance(info, dict) or info.get("kind") not in UNDO_KINDS:
        return None
    loan = get_by_id(Loan, info.get("loan"))
    if loan is None:
        session.pop("desk_undo", None)
        return None
    if info["kind"] == "ausleihe":
        alive = loan.issued_by_id == current_user.id and loan.returned_at is None and _within_window(loan.loaned_at)
        since = loan.loaned_at
    else:
        alive = loan.returned_by_id == current_user.id and _within_window(loan.returned_at)
        since = loan.returned_at
    if not alive:
        session.pop("desk_undo", None)
        return None
    return {"kind": info["kind"], "loan_id": loan.id, "msg": str(info.get("msg") or ""),
            "until": since + timedelta(minutes=UNDO_MINUTES)}


def _fulfilled_reservation(loan: Loan) -> Reservation | None:
    """The reservation that this lend fulfilled (reservations.fulfil_on_loan, same transaction)."""
    return (Reservation.query.filter(Reservation.book_id == loan.book_id, Reservation.user_id == loan.user_id,
                                     Reservation.status == RES_DONE,
                                     Reservation.closed_at >= loan.loaned_at - _RES_WINDOW,
                                     Reservation.closed_at <= loan.loaned_at + _RES_WINDOW)
            .order_by(Reservation.closed_at.desc(), Reservation.id.desc()).first())


def undo_lend(loan: Loan) -> tuple[bool, str]:
    """Take back a lend: delete the still unchanged loan and reopen the reservation it fulfilled."""
    if loan.issued_by_id != current_user.id:
        return False, _("Rückgängig machen kann nur, wer die Ausleihe erfasst hat.")
    if not _within_window(loan.loaned_at):
        return False, _("Rückgängig ist nur innerhalb von {n} Minuten möglich.", n=UNDO_MINUTES)
    title, name, book_id = loan.book.title, loan.user.name, loan.book_id
    try:
        lock_book(book_id)
        fresh = db.session.query(Loan.returned_at, Loan.extensions, Loan.due_changed_at).filter(
            Loan.id == loan.id).first()
        if fresh is None:
            db.session.rollback()
            return False, _("Diese Ausleihe gibt es nicht mehr.")
        if fresh.returned_at is not None:
            db.session.rollback()
            return False, _("Das Buch wurde inzwischen zurückgenommen – Rückgängig ist nicht mehr möglich.")
        if fresh.extensions or fresh.due_changed_at is not None:
            db.session.rollback()
            return False, _("Die Ausleihe wurde inzwischen verlängert – Rückgängig ist nicht mehr möglich.")
        res = _fulfilled_reservation(loan)
        gone = db.session.execute(delete(Loan).where(Loan.id == loan.id, Loan.returned_at.is_(None),
                                                     Loan.extensions == 0, Loan.due_changed_at.is_(None))
                                  .execution_options(synchronize_session=False))
        if gone.rowcount != 1:
            db.session.rollback()
            return False, _("Die Ausleihe wurde inzwischen geändert – Rückgängig ist nicht mehr möglich.")
        restored = False
        if res is not None:
            # back to exactly what it was: held copy (ready_at stays set when fulfilled) or waiting in the queue
            # (created_at – and with it the position – never changes)
            db.session.execute(update(Reservation).where(Reservation.id == res.id, Reservation.status == RES_DONE)
                               .values(status=RES_READY if res.ready_at else RES_WAITING, closed_at=None)
                               .execution_options(synchronize_session=False))
            restored = True
        db.session.commit()
    except OperationalError:
        db.session.rollback()
        return False, _("Die Datenbank ist gerade beschäftigt. Bitte versuchen Sie es gleich noch einmal.")
    db.session.expunge(loan)             # deleted in the database: must not linger in the session
    db.session.expire_all()
    reservations.promote(book_id)        # the copy is free again: as after any return
    msg = _("Ausleihe von „{title}“ an {name} rückgängig gemacht.", title=title, name=name)
    if restored:
        msg += " " + _("Die Vormerkung gilt wieder.")
    return True, msg


def undo_return(loan: Loan) -> tuple[bool, str]:
    """Take back a return: reopen the loan with its old due date – only if the copy is still free for nobody else."""
    if loan.returned_by_id != current_user.id or loan.returned_at is None:
        return False, _("Rückgängig machen kann nur, wer die Rückgabe erfasst hat.")
    if not _within_window(loan.returned_at):
        return False, _("Rückgängig ist nur innerhalb von {n} Minuten möglich.", n=UNDO_MINUTES)
    returned_at, book_id = loan.returned_at, loan.book_id
    try:
        lock_book(book_id)
        if db.session.query(Loan.returned_at).filter(Loan.id == loan.id).scalar() != returned_at:
            db.session.rollback()
            return False, _("Die Ausleihe wurde inzwischen geändert – Rückgängig ist nicht mehr möglich.")
        if db.session.query(Loan.id).filter(Loan.book_id == book_id, Loan.id != loan.id,
                                            Loan.loaned_at >= returned_at).first():
            db.session.rollback()
            return False, _("Das Exemplar wurde inzwischen wieder verliehen – Rückgängig ist nicht mehr möglich.")
        if db.session.query(Reservation.id).filter(Reservation.book_id == book_id,
                                                   Reservation.ready_at >= returned_at).first():
            db.session.rollback()
            return False, _("Das Exemplar ist inzwischen für eine Vormerkung zurückgelegt – Rückgängig ist nicht "
                            "mehr möglich.")
        copies = db.session.query(Book.copies).filter(Book.id == book_id).scalar() or 0
        lent = db.session.query(func.count(Loan.id)).filter(Loan.book_id == book_id,
                                                            Loan.returned_at.is_(None)).scalar() or 0
        held = db.session.query(func.count(Reservation.id)).filter(Reservation.book_id == book_id,
                                                                   Reservation.status == RES_READY).scalar() or 0
        if lent + held >= copies:
            db.session.rollback()
            return False, _("Es ist kein freies Exemplar mehr da – Rückgängig ist nicht mehr möglich.")
        if db.session.query(Loan.id).filter(Loan.book_id == book_id, Loan.user_id == loan.user_id,
                                            Loan.returned_at.is_(None)).first():
            db.session.rollback()
            return False, _("{name} hat dieses Buch bereits ausgeliehen.", name=loan.user.name)
        done = db.session.execute(update(Loan).where(Loan.id == loan.id, Loan.returned_at == returned_at)
                                  .values(returned_at=None, returned_by_id=None)
                                  .execution_options(synchronize_session=False))
        if done.rowcount != 1:
            db.session.rollback()
            return False, _("Die Ausleihe wurde inzwischen geändert – Rückgängig ist nicht mehr möglich.")
        db.session.commit()
    except IntegrityError:            # unique index: the same person has the book open again
        db.session.rollback()
        return False, _("{name} hat dieses Buch bereits ausgeliehen.", name=loan.user.name)
    except OperationalError:
        db.session.rollback()
        return False, _("Die Datenbank ist gerade beschäftigt. Bitte versuchen Sie es gleich noch einmal.")
    db.session.refresh(loan)
    return True, _("Rückgabe von „{title}“ rückgängig gemacht – wieder an {name} verliehen bis {date}.",
                   title=loan.book.title, name=loan.user.name, date=format_day(loan.due_at))


@bp.route("/theke/rueckgaengig", methods=["POST"])
@librarian_required
def desk_undo():
    kind = request.form.get("art", "")
    if kind not in UNDO_KINDS:
        abort(400)
    loan = get_by_id(Loan, parse_id(request.form.get("loan_id")) or 0)
    if loan is None:
        session.pop("desk_undo", None)
        flash(_("Diese Ausleihe gibt es nicht mehr."), "info")
    elif not current_user.can_manage(loan.book):
        abort(403)
    else:
        ok, msg = undo_lend(loan) if kind == "ausleihe" else undo_return(loan)
        session.pop("desk_undo", None)
        flash(msg, "success" if ok else "error")
    mode = "rueckgabe" if request.form.get("modus") == "rueckgabe" else "ausleihe"
    user = (request.form.get("benutzer") or "").strip()[:200]
    return redirect(url_for("loans.desk", modus=mode, benutzer=user or None))


@bp.route("/api/personen")
@librarian_required
def api_people():
    """Person search for the desk and "Lend to user" – local and in Active Directory."""
    from flask import jsonify
    return jsonify(people.search(request.args.get("q", ""), directory=request.args.get("verzeichnis") != "0"))


@bp.route("/api/bestand")
@librarian_required
def api_stock():
    """Collection search at the desk: title, author, ISBN, call number, tag – own collection only."""
    from flask import jsonify
    q = (request.args.get("q") or "").strip()[:100]
    mode = request.args.get("modus", "ausleihe")
    if len(q) < 2:
        return jsonify({"results": [], "more": False})
    like = f"%{_like_escape(q)}%"
    clean = isbnlib.clean_isbn(q)
    isbn13 = isbnlib.search_forms(clean) if len(clean) in (10, 13) else None
    from ..models import occupied_counts
    on_loan = occupied_counts()          # loans plus copies held for reservations
    conds = [Book.title.ilike(like, escape="\\"), Book.subtitle.ilike(like, escape="\\"),
             Book.authors.ilike(like, escape="\\"), Book.tags.ilike(like, escape="\\"),
             Book.signature.ilike(like, escape="\\"), Book.isbn.ilike(like, escape="\\")]
    if isbn13:
        conds.append(Book.isbn.in_(isbn13))
    base = (manageable_books_query(current_user)
            .outerjoin(on_loan, on_loan.c.book_id == Book.id)
            .add_columns(func.coalesce(on_loan.c.n, 0)))
    if mode != "rueckgabe":   # Reference-only items are not even offered for lending
        base = base.filter(lendable_books())
    # Fetch exact matches (call number, ISBN) first and regardless of the limit – otherwise e.g. call number
    # "77" would drop off the list with many partial matches
    exact_conds = [Book.signature == q, func.lower(Book.signature) == q.lower()]
    if isbn13:
        exact_conds.append(Book.isbn.in_(isbn13))
    exact_rows = base.filter(or_(*exact_conds)).order_by(Book.title).limit(12).all()
    exact_ids = {b.id for b, _n in exact_rows}
    rows = base.filter(or_(*conds)).filter(~Book.id.in_(exact_ids or {0})).order_by(Book.title).limit(60).all()
    # At the desk with a selected person: books they may not borrow or already have go to the end
    name = (request.args.get("benutzer") or "").strip()[:200]
    borrower = people.find(name, cached=True) if name and mode != "rueckgabe" else None
    has: set[int] = set()
    held: set[int] = set()     # copies held for the selected person count as available for them
    if borrower is not None and not isinstance(borrower, people.Candidate):
        has = {l.book_id for l in borrower.active_loans}
        held = held_book_ids(borrower)

    def allowed(book):
        return borrower is None or borrower.can_borrow(book)

    def free_for(book, n):
        return max(0, (book.copies or 0) - n) + (1 if book.id in held else 0)

    def rank(row):
        book, n = row
        useful = (n > 0) if mode == "rueckgabe" else (free_for(book, n) > 0 and allowed(book) and book.id not in has)
        return (not useful, (book.title or "").lower())
    rows.sort(key=rank)
    shown = [(b, n, True) for b, n in exact_rows] + [(b, n, False) for b, n in rows]
    results = []
    for book, n, exact in shown[:12]:
        results.append({"id": book.id, "title": book.title, "authors": book.authors or "", "isbn": book.isbn or "",
                        "signature": book.signature or "", "location": book.location or "",
                        "group": book.group.name if book.group else "", "copies": book.copies or 0,
                        "available": free_for(book, n), "on_loan": n, "exact": exact,
                        "has": book.id in has,
                        "allowed": allowed(book) if mode != "rueckgabe" else True})
    return jsonify({"results": results, "more": len(shown) > 12})

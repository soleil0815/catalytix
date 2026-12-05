"""Sending e-mail via SMTP and automatic notifications.

Notifications
  * loan     – confirmation on checkout
  * return   – confirmation on return
  * reminder – reminder X days before the due date (once per loan)
  * overdue  – overdue notice, repeated every N days, at most M times
  * digest   – daily overview of overdue loans for librarians
  * manual   – triggered manually by a librarian
Reminders are combined into one mail per user. The log (MailLog)
prevents duplicate sending – even when several server processes are running.
"""
from __future__ import annotations

import logging
import re
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from flask import current_app, render_template
from sqlalchemy import func, update

from .i18n import _
from .models import (ROLE_ADMIN, ROLE_LIBRARIAN, Loan, MailLog, Setting, User, db, get_bool, get_int,
                     get_setting, set_setting)

log = logging.getLogger(__name__)


class MailError(Exception):
    pass


def _library_name() -> str:
    from .branding import library_name
    return library_name()


# ---------------------------------------------------------------- Sending

@dataclass
class SmtpConfig:
    host: str
    port: int
    security: str
    user: str
    password: str
    sender: str
    sender_name: str
    reply_to: str
    verify: bool
    timeout: int = 15

    @classmethod
    def from_settings(cls, overrides: dict | None = None) -> "SmtpConfig":
        o = overrides or {}

        def s(key):
            return o[key] if key in o else get_setting(key)

        try:
            port = int(s("smtp_port") or 0)
        except ValueError:
            port = 0
        security = s("smtp_security") or "starttls"
        return cls(host=(s("smtp_host") or "").strip(), port=port or {"ssl": 465, "starttls": 587}.get(security, 25),
                   security=security, user=(s("smtp_user") or "").strip(), password=s("smtp_password") or "",
                   sender=(s("smtp_from") or "").strip(),
                   sender_name=(s("smtp_from_name") or _library_name()).strip(),
                   reply_to=(s("smtp_reply_to") or "").strip(),
                   verify=(s("smtp_verify_cert") or "1") in ("1", "true", "on"))


def _ssl_context(verify: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def smtp_connect(cfg: SmtpConfig) -> smtplib.SMTP:
    if not cfg.host:
        raise MailError(_("Kein SMTP-Server eingetragen."))
    try:
        if cfg.security == "ssl":
            smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=_ssl_context(cfg.verify))
        else:
            smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)
            smtp.ehlo()
            if cfg.security == "starttls":
                if not smtp.has_extn("starttls"):
                    smtp.quit()
                    raise MailError(_("Der Server bietet kein STARTTLS an. Sicherheit auf „keine“ oder „SSL/TLS“ stellen."))
                smtp.starttls(context=_ssl_context(cfg.verify))
                smtp.ehlo()
        if cfg.user:
            smtp.login(cfg.user, cfg.password)
        return smtp
    except MailError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError(_("Anmeldung am SMTP-Server fehlgeschlagen ({code}): {error}",
                          code=exc.smtp_code, error=_decode(exc.smtp_error))) from exc
    except ssl.SSLCertVerificationError as exc:
        raise MailError(_("Zertifikat des SMTP-Servers nicht vertrauenswürdig ({reason}). "
                          "Ggf. „Zertifikat prüfen“ abschalten (nur intern).", reason=exc.verify_message)) from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(_("SMTP-Server {host}:{port} – {error}", host=cfg.host, port=cfg.port,
                          error=f"{exc.__class__.__name__}: {exc}")) from exc


def _decode(v):
    return v.decode(errors="replace") if isinstance(v, bytes) else str(v)


def _one_line(value: str) -> str:
    """Headers must not contain line breaks (e.g. from a book title)."""
    return " ".join(str(value or "").split())


def build_message(cfg: SmtpConfig, to: str, subject: str, text: str, html: str | None = None) -> EmailMessage:
    if not cfg.sender:
        raise MailError(_("Keine Absenderadresse eingetragen."))
    if not valid_email(to):
        raise MailError(_("Ungültige Empfängeradresse: {address}", address=_one_line(to)[:100]))
    subject = _one_line(subject)
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.sender_name, cfg.sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg.sender.split("@")[-1] or None)
    msg["Auto-Submitted"] = "auto-generated"
    if cfg.reply_to:
        msg["Reply-To"] = cfg.reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


class SharedSmtp:
    """One SMTP connection for a batch send that reconnects once after being disconnected."""

    def __init__(self, cfg: SmtpConfig):
        self.cfg = cfg
        self.conn = smtp_connect(cfg)
        self.reconnect_failed = False

    def send(self, msg):
        try:
            return self.conn.send_message(msg)
        except smtplib.SMTPServerDisconnected:
            try:
                self.conn = smtp_connect(self.cfg)
            except MailError:
                self.reconnect_failed = True
                raise
            return self.conn.send_message(msg)

    def quit(self):
        try:
            self.conn.quit()
        except Exception:  # noqa: BLE001
            pass


def send_mail(to: str, subject: str, text: str, html: str | None = None, *, kind: str,
              loan_ids: list[int] | None = None, user_id: int | None = None,
              cfg: SmtpConfig | None = None, smtp: "smtplib.SMTP | SharedSmtp | None" = None) -> tuple[bool, str]:
    """Sends a mail and logs it (one log line per loan).

    smtp: an open connection or SharedSmtp (batch send) – SharedSmtp reconnects if the server
    dropped the connection along the way (message limit per connection, idle timeout)."""
    cfg = cfg or SmtpConfig.from_settings()
    error = ""
    try:
        msg = build_message(cfg, to, subject, text, html)
        own = smtp is None
        if isinstance(smtp, SharedSmtp):
            refused = smtp.send(msg)
            own, conn = False, None
        else:
            conn = smtp or smtp_connect(cfg)
        try:
            if conn is not None:
                refused = conn.send_message(msg)
            if refused:
                raise MailError(_("Empfänger abgelehnt: {recipients}", recipients=", ".join(refused)))
        finally:
            if own:
                try:
                    conn.quit()
                except Exception:  # noqa: BLE001
                    pass
    except MailError as exc:
        error = str(exc)
    except ValueError as exc:   # invalid header or similar – never let the request fail
        error = _("Ungültige Nachricht: {error}", error=exc)
    except (OSError, smtplib.SMTPException) as exc:
        error = f"{exc.__class__.__name__}: {_decode(getattr(exc, 'smtp_error', exc))}"
    status = "error" if error else "sent"
    for lid in (loan_ids or [None]):
        db.session.add(MailLog(kind=kind, to_addr=to[:300], subject=subject[:300], status=status,
                               error=error[:1000], loan_id=lid, user_id=user_id))
    db.session.commit()
    if error:
        log.warning("Mail to %s (%s) failed: %s", to, kind, error)
    return not error, error


# ---------------------------------------------------------------- Content

def _mail_link(url: str, base: str) -> str:
    """Imprint/privacy link for a mail: absolute addresses as they are, a path ("/datenschutz") only together
    with app_base_url (a mail has no page it could be relative to), anything else not at all."""
    url = (url or "").strip()
    if re.search(r"[\x00-\x20\x7f]", url):     # browsers drop tabs/line breaks: "/<tab>/host" would be "//host"
        return ""
    if url.startswith(("https://", "http://")):
        return url
    if url.startswith("/") and not url.startswith(("//", "/\\")) and base:
        return base + url
    return ""


def _ctx(**extra) -> dict:
    from .branding import mail_colors
    base = (get_setting("app_base_url") or "").rstrip("/")
    logo = get_setting("brand_logo")
    # logo only as PNG (many mail clients don't display SVG) and only with a known address
    logo_url = f"{base}/branding/{logo}" if base and logo and not logo.endswith(".svg") else ""
    return {"library_name": _library_name(), "base_url": base,
            "mail_logo_url": logo_url, "mail_logo_plate": get_setting("brand_logo_plate") == "1",
            "mail_show_text": get_setting("brand_logo_text") != "0", **mail_colors(),
            "footer": get_setting("mail_footer"), "today": date.today(),
            "imprint_url": _mail_link(get_setting("imprint_url"), base),
            "privacy_url": _mail_link(get_setting("privacy_url"), base),
            "max_ext": get_int("max_extensions", 2), "self_extend": get_bool("self_extend"), **extra}


def render_mail(template: str, **ctx) -> tuple[str, str, str]:
    """Returns (subject, text, HTML) from templates/mail/<template>.txt/.html.

    The first line of the .txt template is the subject."""
    from .i18n import force_locale, user_language
    lang = ctx.pop("lang", None) or (user_language(ctx["user"]) if ctx.get("user") is not None else None)
    if not lang:   # without a recipient (e.g. test mail): language of the current request
        from .i18n import get_locale
        lang = get_locale()
    with force_locale(lang):   # in the recipient's language
        c = _ctx(**ctx)
        raw = render_template(f"mail/{template}.txt", **c).strip("\n")
        subject, _sep, body = raw.partition("\n")
        html = render_template(f"mail/{template}.html", subject=subject.strip(), **c)
    return subject.strip(), body.strip() + "\n", html


EMAIL_RE = __import__("re").compile(r"^[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+$")


def valid_email(addr: str) -> bool:
    """Exactly one simple address – no commas/spaces (otherwise multiple recipients would be possible)."""
    return bool(addr) and len(addr) <= 254 and bool(EMAIL_RE.match(addr))


def mail_active() -> bool:
    return get_bool("mail_enabled") and bool(get_setting("smtp_host"))


def can_notify(user: User | None) -> bool:
    return bool(user and user.active and valid_email(user.email or "") and user.email_notifications)


def _send_async(fn, *args):
    """Send mail in the background so checkout/return don't wait for the SMTP server."""
    app = current_app._get_current_object()
    if app.config.get("MAIL_SYNC") or app.config.get("TESTING"):
        fn(*args)
        return

    def run():
        with app.app_context():
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("Background mail sending failed")

    threading.Thread(target=run, daemon=True).start()


def _loan_mail(loan_id: int, template: str, kind: str):
    loan = db.session.get(Loan, loan_id)
    if loan is None or not can_notify(loan.user):
        return
    subject, text, html = render_mail(template, loan=loan, user=loan.user, book=loan.book)
    send_mail(loan.user.email, subject, text, html, kind=kind, loan_ids=[loan.id], user_id=loan.user_id)


def notify_loan(loan: Loan):
    if mail_active() and get_bool("mail_on_loan") and can_notify(loan.user):
        _send_async(_loan_mail, loan.id, "loan", "loan")


def notify_return(loan: Loan):
    if mail_active() and get_bool("mail_on_return") and can_notify(loan.user):
        _send_async(_loan_mail, loan.id, "return", "return")


def _reservation_mail(res_id: int):
    from .models import Reservation
    res = db.session.get(Reservation, res_id)
    if res is None or res.status != "ready" or not can_notify(res.user):
        return
    subject, text, html = render_mail("reservation_ready", res=res, user=res.user, book=res.book)
    send_mail(res.user.email, subject, text, html, kind="reservation", user_id=res.user_id)


def notify_reservation_ready(res) -> None:
    """Reserved book is ready for pickup – always when e-mail is set up (otherwise it's visible in the app)."""
    if mail_active() and can_notify(res.user):
        _send_async(_reservation_mail, res.id)


def send_manual_reminder(loan: Loan) -> tuple[bool, str]:
    if not mail_active():
        return False, _("E-Mail-Versand ist nicht eingerichtet.")
    if not can_notify(loan.user):
        return False, _("{name} hat keine E-Mail-Adresse oder hat Benachrichtigungen abgeschaltet.", name=loan.user.name)
    subject, text, html = render_mail("reminder", user=loan.user, due_soon=[] if loan.is_overdue else [loan],
                                      overdue=[loan] if loan.is_overdue else [])
    return send_mail(loan.user.email, subject, text, html, kind="manual", loan_ids=[loan.id], user_id=loan.user_id)


# ---------------------------------------------------------------- Daily reminders

def _sent_logs(loan_ids: list[int]) -> dict[tuple[int, str], list[datetime]]:
    """Send times of reminders and overdue notices per (loan, kind) – in a few queries."""
    sent: dict[tuple[int, str], list[datetime]] = {}
    for start in range(0, len(loan_ids), 500):
        chunk = loan_ids[start:start + 500]
        rows = (db.session.query(MailLog.loan_id, MailLog.kind, MailLog.created_at)
                .filter(MailLog.loan_id.in_(chunk), MailLog.kind.in_(("reminder", "overdue")),
                        MailLog.status == "sent").all())
        for loan_id, kind, created in rows:
            sent.setdefault((loan_id, kind), []).append(created)
    return sent


def collect_due(today: date | None = None) -> dict[int, dict]:
    """Determines per user which loans need a reminder or an overdue notice.

    After a renewal (Loan.due_changed_at), earlier reminders and overdue notices no longer count –
    for the new due date, reminders and, if needed, overdue notices are sent again."""
    from sqlalchemy.orm import joinedload
    today = today or date.today()
    per_user: dict[int, dict] = {}
    remind_on, overdue_on = get_bool("mail_reminder"), get_bool("mail_overdue")
    if not (remind_on or overdue_on):
        return {}
    active = Loan.query.options(joinedload(Loan.user)).filter(Loan.returned_at.is_(None)).all()
    rem_days = get_int("mail_reminder_days", 2)
    repeat = max(1, get_int("mail_overdue_repeat_days", 7))
    max_over = get_int("mail_overdue_max", 3)
    sent = _sent_logs([l.id for l in active])
    for loan in active:
        if not can_notify(loan.user):
            continue
        since = loan.due_changed_at

        def times(kind):
            return [t for t in sent.get((loan.id, kind), []) if since is None or t >= since]
        bucket = per_user.setdefault(loan.user_id, {"user": loan.user, "due_soon": [], "overdue": []})
        days_left = (loan.due_at - today).days
        if remind_on and 0 <= days_left <= rem_days and not times("reminder"):
            bucket["due_soon"].append(loan)
        elif overdue_on and days_left < 0:
            prev = times("overdue")
            if max_over and len(prev) >= max_over:
                continue
            if not prev or (today - max(prev).date()).days >= repeat:
                bucket["overdue"].append(loan)
    return {uid: b for uid, b in per_user.items() if b["due_soon"] or b["overdue"]}


RUN_LOCK_MINUTES = 30   # a send run counts as "running" for at most this long (crashed process)


def _claim_run() -> str | None:
    """Lock for a send run – "Send now" and the daily run in another process must not
    overlap (otherwise reminders go out twice). Returns the token for releasing it, or None."""
    from datetime import timedelta
    key = "mail_running"
    if db.session.get(Setting, key) is None:
        try:
            db.session.add(Setting(key=key, value=""))
            db.session.commit()
        except Exception:  # noqa: BLE001 – another process was faster
            db.session.rollback()
    now = datetime.now()
    stale = (now - timedelta(minutes=RUN_LOCK_MINUTES)).isoformat(timespec="seconds")
    token = now.isoformat(timespec="microseconds")
    res = db.session.execute(update(Setting).where(Setting.key == key, (Setting.value == "") | (Setting.value < stale))
                             .values(value=token))
    db.session.commit()
    return token if res.rowcount == 1 else None


def _release_run(token: str) -> None:
    db.session.rollback()
    db.session.execute(update(Setting).where(Setting.key == "mail_running", Setting.value == token).values(value=""))
    db.session.commit()


def run_notifications(today: date | None = None) -> dict:
    """Sends reminders, overdue notices and the librarian digest. Returns statistics."""
    stats = {"sent": 0, "errors": 0, "loans": 0, "digest": 0}
    if not mail_active():
        stats["skipped"] = "inactive"
        return stats
    token = _claim_run()
    if token is None:
        stats["skipped"] = "running"
        return stats
    try:
        return _run_notifications(stats, today)
    finally:
        _release_run(token)


def _run_notifications(stats: dict, today: date | None) -> dict:
    today = today or date.today()
    cfg = SmtpConfig.from_settings()
    smtp = None
    try:
        smtp = SharedSmtp(cfg)
    except MailError as exc:
        stats["errors"] += 1
        stats["error"] = str(exc)
        log.warning("Reminder run: %s", exc)
        return stats
    try:
        for bucket in collect_due(today).values():
            user = bucket["user"]
            subject, text, html = render_mail("reminder", user=user, due_soon=bucket["due_soon"],
                                              overdue=bucket["overdue"])
            ok_r = ok_o = True
            if bucket["due_soon"]:
                ok_r, _err = send_mail(user.email, subject, text, html, kind="reminder", cfg=cfg, smtp=smtp,
                                    loan_ids=[l.id for l in bucket["due_soon"]], user_id=user.id)
            if bucket["overdue"]:
                if bucket["due_soon"]:  # same mail, just log it additionally
                    for l in bucket["overdue"]:
                        db.session.add(MailLog(kind="overdue", to_addr=user.email, subject=subject,
                                               status="sent" if ok_r else "error", loan_id=l.id, user_id=user.id))
                    db.session.commit()
                    ok_o = ok_r
                else:
                    ok_o, _err = send_mail(user.email, subject, text, html, kind="overdue", cfg=cfg, smtp=smtp,
                                        loan_ids=[l.id for l in bucket["overdue"]], user_id=user.id)
            ok = ok_r and ok_o
            stats["sent" if ok else "errors"] += 1
            stats["loans"] += len(bucket["due_soon"]) + len(bucket["overdue"])

        if get_bool("mail_digest"):
            stats["digest"] = _send_digests(cfg, smtp, today)
    finally:
        smtp.quit()
    if smtp.reconnect_failed and stats["errors"]:
        # server became unreachable along the way: release the day so a later run catches up on the rest
        stats["error"] = _("Verbindung zum Mailserver während des Versands verloren.")
    return stats


def _send_digests(cfg, smtp, today) -> int:
    overdue = (Loan.query.filter(Loan.returned_at.is_(None), Loan.due_at < today)
               .order_by(Loan.due_at).all())
    if not overdue:
        return 0
    sent = 0
    day_start = datetime.combine(today, datetime.min.time())
    managers = User.query.filter(User.role.in_([ROLE_LIBRARIAN, ROLE_ADMIN]), User.active.is_(True)).all()
    for m in managers:
        if not can_notify(m):
            continue
        mine = [l for l in overdue if m.can_manage(l.book)]
        if not mine:
            continue
        if MailLog.query.filter(MailLog.kind == "digest", MailLog.user_id == m.id, MailLog.status == "sent",
                                MailLog.created_at >= day_start).first():
            continue   # already sent today (e.g. "Send now" or send-reminders in addition)
        subject, text, html = render_mail("digest", user=m, loans=mine)
        ok, _err = send_mail(m.email, subject, text, html, kind="digest", cfg=cfg, smtp=smtp, user_id=m.id)
        sent += 1 if ok else 0
    return sent


# ---------------------------------------------------------------- Schedule

def _claim_today(today_str: str, key: str = "mail_last_run") -> bool:
    """Atomically claim "I'm running today" – prevents duplicate runs with multiple processes."""
    if db.session.get(Setting, key) is None:
        try:
            db.session.add(Setting(key=key, value=""))
            db.session.commit()
        except Exception:  # noqa: BLE001 – another process was faster
            db.session.rollback()
    res = db.session.execute(update(Setting).where(Setting.key == key, Setting.value != today_str)
                             .values(value=today_str))
    db.session.commit()
    return res.rowcount == 1


RETRY_MINUTES = 15   # after a connection error, retry no sooner than this much later


def run_scheduled(now: datetime | None = None) -> dict | None:
    from datetime import timedelta
    now = now or datetime.now()
    if not mail_active() or now.hour < get_int("mail_hour", 7):
        return None
    retry_after = get_setting("mail_retry_after")
    if retry_after and retry_after > now.isoformat(timespec="seconds"):
        return None
    today_str = now.date().isoformat()
    row = db.session.get(Setting, "mail_last_run")
    previous = row.value if row is not None else ""
    if not _claim_today(today_str):
        return None
    stats = run_notifications(now.date())
    if stats.get("error"):
        # SMTP unreachable or similar: release the day again so a later run catches up
        db.session.execute(update(Setting).where(Setting.key == "mail_last_run", Setting.value == today_str)
                           .values(value=previous or ""))
        set_setting("mail_retry_after", (now + timedelta(minutes=RETRY_MINUTES)).isoformat(timespec="seconds"))
    elif retry_after:
        set_setting("mail_retry_after", "")
    set_setting("mail_last_result", stats_record(now, stats))
    db.session.commit()
    log.info("Reminder run: %s", stats)
    return stats


def stats_record(when: datetime, stats: dict, manual: bool = False) -> str:
    """Store the result of a run language-neutrally (displayed in the viewer's language)."""
    import json
    return json.dumps({"at": when.isoformat(timespec="minutes"), "manual": manual, "stats": stats})


def last_result_text(raw: str) -> str:
    import json
    from .i18n import format_datetime
    try:
        rec = json.loads(raw)
        at = datetime.fromisoformat(rec["at"])
    except (ValueError, TypeError, KeyError):
        return raw or ""   # older entries (finished German text)
    label = format_datetime(at) + (" " + _("(manuell)") if rec.get("manual") else "")
    return f"{label}: {format_stats(rec.get('stats') or {})}"


def format_stats(stats: dict) -> str:
    if stats.get("skipped"):
        if stats["skipped"] == "running":
            return _("Ein Versand läuft gerade schon – bitte gleich noch einmal versuchen.")
        return _("E-Mail-Versand ist nicht aktiv.") if stats["skipped"] == "inactive" else str(stats["skipped"])
    if stats.get("error"):
        return _("Fehler – {error}", error=stats["error"])
    txt = _("{sent} Mail(s) an Leser zu {loans} Ausleihe(n)", sent=stats["sent"], loans=stats["loans"])
    if stats.get("digest"):
        txt += ", " + _("{n} Übersicht(en) an Verwalter", n=stats["digest"])
    if stats.get("errors"):
        txt += ", " + _("{n} Fehler", n=stats["errors"])
    return txt


def cleanup_unverified(days: int = 7) -> int:
    """Delete self-registered accounts whose e-mail was not confirmed after X days."""
    from datetime import timedelta
    limit = datetime.now() - timedelta(days=days)
    stale = User.query.filter(User.self_registered.is_(True), User.email_verified.is_(False),
                              User.created_at < limit).all()
    from .retention import OpenLoans, delete_user
    books = []
    deleted = 0
    for u in stale:
        if not u.active_loans:
            try:
                books += delete_user(u)   # also with completed loans (otherwise IntegrityError)
            except OpenLoans:             # lent in the meantime: keep the account
                continue
            deleted += 1
    if stale:
        db.session.commit()
        from .reservations import promote_after_delete
        promote_after_delete(books)
    if deleted:
        log.info("%d unconfirmed registration(s) deleted", deleted)
    return deleted


_scheduler_started = False


def start_scheduler(app, interval: int = 300):
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop():
        time.sleep(20)
        while True:
            try:
                with app.app_context():
                    from .backup import run_daily as run_backup_daily
                    from .retention import run_daily as run_retention_daily
                    from .lockout import cleanup as cleanup_lockouts
                    cleanup_unverified()
                    cleanup_lockouts()
                    run_backup_daily()      # back up first, then clean up
                    run_retention_daily()
                    from .updatecheck import run_daily as run_update_check
                    run_update_check()
                    from .reservations import enabled as reservations_on, expire_due
                    if reservations_on():
                        expire_due()        # uncollected reservations: it's the next person's turn
                    run_scheduled()
            except Exception:  # noqa: BLE001
                log.exception("Error in the reminder schedule")
            time.sleep(interval)

    threading.Thread(target=loop, name="catalytix-mail", daemon=True).start()

    def directory_loop():
        # separate thread: a slow AD doesn't hold up the reminders
        time.sleep(30)
        while True:
            try:
                with app.app_context():
                    from .people import run_scheduled_sync
                    run_scheduled_sync()
            except Exception:  # noqa: BLE001
                log.exception("Error during the AD sync")
            time.sleep(interval)

    threading.Thread(target=directory_loop, name="catalytix-ad-sync", daemon=True).start()


__all__ = ["MailError", "SmtpConfig", "send_mail", "smtp_connect", "render_mail", "notify_loan", "notify_return",
           "notify_reservation_ready",
           "send_manual_reminder", "run_notifications", "run_scheduled", "collect_due", "format_stats",
           "start_scheduler", "mail_active", "can_notify"]

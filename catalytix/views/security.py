"""Two-factor login: login step 2 and management in the profile."""
from __future__ import annotations

import logging
import time

from flask import (Blueprint, abort, flash, jsonify, redirect, render_template, request, session,
                   url_for)
from flask_login import current_user, login_required, login_user

from .. import lockout, sessions, twofa
from ..i18n import _
from ..models import User, WebAuthnCredential, db, get_setting
from . import form_str, safe_next
from ..logmark import personal

bp = Blueprint("security", __name__)
log = logging.getLogger(__name__)

PENDING_TTL = 300  # seconds for the second step
RECENT_AUTH = 600  # managing sign-in factors: password or second factor confirmed at most this long ago (3.6.0)
AUTH_AT_KEY = "auth_at"   # time of the last sign-in or confirmation in this session


# ---------------------------------------------------------------- Login

def start_login(user: User, remember: bool, next_url: str | None):
    """After a successful password check: either second factor or sign in directly."""
    from datetime import datetime
    from .. import netzone
    session.pop("mfa_pending", None)
    session.pop("mfa_skipped", None)
    session.pop("mfa_ok", None)
    internal = netzone.is_internal()
    if twofa.should_challenge(user, internal):
        session["mfa_pending"] = {"uid": user.id, "remember": bool(remember), "next": next_url or "",
                                  "ts": time.time()}
        return redirect(url_for("security.challenge"))
    # Second factor skipped only because of "internal network"? Then the session is valid internally only:
    # no "stay signed in", and a new login is required from outside.
    skipped = internal and twofa.needed_outside(user)
    if skipped:
        remember = False
    user.last_login = datetime.now()
    db.session.commit()
    _sign_in(user, remember, internal)
    if skipped:
        session["mfa_skipped"] = True
    if twofa.must_set_up(user, internal):
        session["mfa_setup"] = True
        flash(_("Bitte richten Sie jetzt einen zweiten Faktor ein (Authenticator-App oder Sicherheitsschlüssel)."), "warning")
        return redirect(url_for("security.settings"))
    return redirect(safe_next(next_url) or url_for("main.dashboard"))


def _sign_in(user: User, remember: bool, internal: bool) -> None:
    """login_user with the rules of the automatic sign-out: no "stay signed in" where a shorter limit
    applies or the session is to end with the browser; activity counts from now."""
    from .. import autologout
    login_user(user, remember=False)     # "stay signed in" = long-lived session cookie, see autologout.py
    session[autologout.STAY_KEY] = bool(remember) and autologout.remember_allowed(user, internal)
    autologout.apply_cookie_mode(user, internal)
    autologout.touch(force=True)
    session[AUTH_AT_KEY] = int(time.time())   # password, second factor or passkey: just confirmed


def _pending_user() -> User | None:
    p = session.get("mfa_pending")
    if not p or time.time() - p.get("ts", 0) > PENDING_TTL:
        session.pop("mfa_pending", None)
        return None
    user = db.session.get(User, p["uid"])
    return user if user is not None and user.active else None


def _finish(user: User):
    from datetime import datetime
    p = session.pop("mfa_pending", {})
    session.pop("webauthn_state", None)
    session.pop("mfa_skipped", None)
    user.last_login = datetime.now()
    db.session.commit()
    from .. import netzone
    _sign_in(user, bool(p.get("remember", False)), netzone.is_internal())
    session["mfa_ok"] = True   # second factor confirmed in this login (for managing factors)
    return safe_next(p.get("next")) or url_for("main.dashboard")


MFA_MAX_FAILS = 10   # failed second-factor attempts per login, then the password is required again


def _account_throttled(user: User) -> bool:
    """Account-wide throttle (many failed attempts from many addresses): only reject, the pending login
    or running session remains – otherwise an attacker could terminate it through failed attempts."""
    from .. import netzone
    return (lockout.user_throttled(user.username, internal=netzone.is_internal()) or lockout.ip_throttled()
            or lockout.mfa_daily_exceeded(user.username))


def _too_many_mfa_fails(user: User) -> bool:
    """Too many wrong codes for this (still pending) login or for the account overall?

    Counting happens in the database – replaying an old session cookie therefore doesn't help.
    When exceeded, the pending login is discarded."""
    p = session.get("mfa_pending") or {}
    if lockout.mfa_fails_since(user.username, p.get("ts", 0)) >= MFA_MAX_FAILS:
        session.pop("mfa_pending", None)
        session.pop("webauthn_state", None)
        if current_user.is_authenticated:
            # Subsequent confirmation (step-up) from a running session: the session ends too,
            # otherwise the counter could be reset over and over by restarting.
            sessions.sign_out()
        log.warning("Too many failed second-factor attempts for %s – sign-in discarded", personal(user.username))
        return True
    return False


def _fail_key(user: User) -> str:
    return f"2fa|{user.username.lower()}|{request.remote_addr}"


@bp.route("/login/2fa", methods=["GET", "POST"])
def challenge():
    user = _pending_user()
    if user is None:
        flash(_("Die Anmeldung ist abgelaufen. Bitte erneut anmelden."), "info")
        return redirect(url_for("main.login"))
    key = _fail_key(user)
    mode = request.values.get("modus", "")
    if request.method == "POST":
        if _too_many_mfa_fails(user):
            flash(_("Zu viele Fehlversuche beim zweiten Faktor. Bitte melden Sie sich erneut an."), "error")
            return redirect(url_for("main.login"))
        if lockout.throttled(key) or _account_throttled(user):
            flash(_("Zu viele Fehlversuche. Bitte warten Sie einige Minuten."), "error")
            return render_template("security/challenge.html", user=user, mode=mode), 429
        code = form_str("code", 40)
        ok = False
        if mode == "wiederherstellung":
            ok = twofa.use_recovery_code(user, code)
            if ok:
                left = twofa.recovery_codes_left(user)
                flash(_("Mit Wiederherstellungscode angemeldet. Noch {n} Code(s) übrig.", n=left), "warning")
        else:
            ok = twofa.verify_user_totp(user, code)
        if ok:
            lockout.clear(key)
            return redirect(_finish(user))
        lockout.fail(key, user.username)
        log.info("2FA failed for %s", personal(user.username))
        flash(_("Der Code ist ungültig."), "error")
    keys = [c for c in user.webauthn_credentials if c.rp_id == twofa.rp_id_for(request.host)]
    # 3.4.2: name the passkey – on the phone the saved password is easily picked instead of the passkey, and
    # "Sicherheitsschlüssel" alone sounds like a USB stick only
    kinds = {"passkey" if c.passkey else "key" for c in keys}
    key_kind = "both" if len(kinds) > 1 else (kinds.pop() if kinds else "")
    return render_template("security/challenge.html", user=user, mode=mode,
                           totp_broken=twofa.totp_unreadable(user), has_keys=bool(keys), key_kind=key_kind)


@bp.route("/login/2fa/schluessel/start", methods=["POST"])
def challenge_key_begin():
    user = _pending_user()
    if user is None:
        return jsonify({"ok": False, "error": _("Anmeldung abgelaufen.")}), 400
    options, state = twofa.webauthn_auth_begin(user, twofa.rp_id_for(request.host))
    if options is None:
        return jsonify({"ok": False, "error": _("Für diese Adresse ist kein Sicherheitsschlüssel registriert.")}), 400
    session["webauthn_state"] = state
    return jsonify({"ok": True, "options": options})


@bp.route("/login/2fa/schluessel/pruefen", methods=["POST"])
def challenge_key_complete():
    user = _pending_user()
    state = session.pop("webauthn_state", None)
    if user is None or state is None:
        return jsonify({"ok": False, "error": _("Anmeldung abgelaufen.")}), 400
    if not twofa.consume_challenge(state):
        # 3.6.0: this challenge was already answered – an old copy of the session cookie sent again
        log.warning("WebAuthn second step of %s refused: challenge already used", personal(user.username))
        return jsonify({"ok": False, "error": _("Anmeldung abgelaufen.")}), 400
    key = _fail_key(user)
    if _too_many_mfa_fails(user):
        flash(_("Zu viele Fehlversuche beim zweiten Faktor. Bitte melden Sie sich erneut an."), "error")
        return jsonify({"ok": False, "error": _("Zu viele Fehlversuche beim zweiten Faktor. Bitte melden Sie sich "
                                                "erneut an."),
                        "redirect": url_for("main.login")}), 429
    if lockout.throttled(key) or _account_throttled(user):
        return jsonify({"ok": False, "error": _("Zu viele Fehlversuche.")}), 429
    try:
        ok = twofa.webauthn_auth_complete(user, twofa.rp_id_for(request.host), state, request.get_json(force=True))
    except Exception as exc:  # noqa: BLE001
        log.info("WebAuthn sign-in %s failed: %s", personal(user.username), exc)
        ok = False
    if not ok:
        lockout.fail(key, user.username)
        return jsonify({"ok": False, "error": _("Sicherheitsschlüssel wurde nicht akzeptiert.")}), 400
    lockout.clear(key)
    return jsonify({"ok": True, "redirect": _finish(user)})


# ---------------------------------------------------------------- Sign-in with a passkey (3.3.0)

def _passkey_key() -> str:
    return f"passkey|{request.remote_addr}"


def _passkey_refused(message: str | None = None, status: int = 400):
    return jsonify({"ok": False, "error": message or _("Der Passkey wurde nicht akzeptiert.")}), status


@bp.route("/login/passkey/start", methods=["POST"])
def passkey_begin():
    if not twofa.passkey_enabled():
        abort(404)
    if current_user.is_authenticated:
        return jsonify({"ok": True, "redirect": url_for("main.dashboard")})
    if lockout.throttled(_passkey_key()) or lockout.ip_throttled():
        return _passkey_refused(_("Zu viele Fehlversuche. Bitte warten Sie einige Minuten."), 429)
    options, state = twofa.passkey_auth_begin(twofa.rp_id_for(request.host))
    session["passkey_state"] = state
    session["passkey_ts"] = time.time()
    return jsonify({"ok": True, "options": options})


@bp.route("/login/passkey/pruefen", methods=["POST"])
def passkey_complete():
    """A passkey is two factors at once (device + fingerprint/face/PIN): no password, no second step. AD accounts
    are checked live in AD before (twofa.py does not know the AD)."""
    if not twofa.passkey_enabled():
        abort(404)
    state = session.pop("passkey_state", None)
    started = session.pop("passkey_ts", 0)
    if state is None or time.time() - float(started or 0) > PENDING_TTL:
        return _passkey_refused(_("Anmeldung abgelaufen."))
    key = _passkey_key()
    if lockout.throttled(key) or lockout.ip_throttled():
        return _passkey_refused(_("Zu viele Fehlversuche. Bitte warten Sie einige Minuten."), 429)
    if not twofa.consume_challenge(state):
        # 3.6.0: this challenge was already answered – an old copy of the session cookie sent again
        log.warning("Passkey sign-in refused: challenge already used")
        lockout.fail(key, "")
        return _passkey_refused(_("Anmeldung abgelaufen."))
    payload = request.get_json(force=True, silent=True) or {}
    try:
        user = twofa.passkey_auth_complete(twofa.rp_id_for(request.host), state, payload.get("credential") or {})
    except Exception as exc:  # noqa: BLE001 – never give details to the client
        log.info("Passkey sign-in failed: %s", exc)
        user = None
    if user is None:
        lockout.fail(key, "")
        return _passkey_refused()
    if not user.active or user.pending_approval or (user.self_registered and not user.email_verified):
        log.info("Passkey sign-in of %s refused: account not active", personal(user.username))
        lockout.fail(key, user.username)
        return _passkey_refused()
    if user.auth_source == "ldap":
        refused = _check_ad_for_passkey(user)
        if refused is not None:
            return refused
    lockout.clear(key)
    from datetime import datetime
    from .. import netzone
    session.pop("mfa_pending", None)
    session.pop("mfa_skipped", None)
    user.last_login = datetime.now()
    db.session.commit()
    _sign_in(user, bool(payload.get("remember")), netzone.is_internal())
    session["mfa_ok"] = True       # a passkey is a confirmed second factor (managing factors allowed)
    log.info("Passkey sign-in of %s", personal(user.username))
    return jsonify({"ok": True, "redirect": safe_next(str(payload.get("next") or "")) or url_for("main.dashboard")})


def _check_ad_for_passkey(user: User):
    """None = allowed; otherwise the JSON refusal. Needs the service account; AD unreachable → refused."""
    from ..ldap_auth import Directory, LDAPError, ldap_enabled
    from .main import same_person, sync_ldap_user
    if not ldap_enabled() or not get_setting("ldap_bind_dn"):
        log.warning("Passkey sign-in of AD account %s refused: no service account to check it in AD", personal(user.username))
        return _passkey_refused(_("Für dieses Konto ist die Anmeldung mit Passkey nicht möglich. Bitte melden Sie "
                                  "sich mit Ihrem Passwort an."))
    try:
        info = Directory().check_for_passkey(user.username)
    except LDAPError as exc:
        log.warning("Passkey sign-in of %s refused: AD not reachable (%s)", personal(user.username), exc)
        return _passkey_refused(_("Die Anmeldung mit Passkey ist gerade nicht möglich. Bitte melden Sie sich mit "
                                  "Ihrem Passwort an."), 503)
    if info is not None and not same_person(user, info):
        log.warning("Passkey sign-in of %s refused: the name belongs to a different person in AD", personal(user.username))
        info = None
    # 3.5.1: a passkey proves the device, not the AD password – only the immutable AD identifier shows that the
    # account behind the name is still the same person (a reassigned name would otherwise hand over the account and
    # the new owner's role). Without an identifier on both sides: password sign-in only.
    if info is not None and not user.ldap_guid:
        # not stored yet (older account): no failed attempt – one password sign-in stores it
        log.info("Passkey sign-in of %s refused: no AD identifier stored yet", personal(user.username))
        return _passkey_refused(_("Bitte melden Sie sich einmal mit Ihrem Passwort an – danach funktioniert die "
                                  "Anmeldung mit Passkey wieder."))
    if info is not None and not (info.guid and user.ldap_guid == info.guid):
        log.info("Passkey sign-in of %s refused: AD identifier missing or changed", personal(user.username))
        info = None
    if info is None or info.role is None:
        log.info("Passkey sign-in of %s refused: not (or no longer) allowed in AD", personal(user.username))
        lockout.fail(_passkey_key(), user.username)
        return _passkey_refused()
    sync_ldap_user(info, user)
    db.session.commit()
    session["ldap_ok_at"] = int(time.time())
    return None


# ---------------------------------------------------------------- Profile: security

def _render_settings(**extra):
    rp = twofa.rp_id_for(request.host)
    return render_template("security/settings.html", rp_id=rp, required=twofa.required_for(current_user),
                           passkeys_on=twofa.passkey_enabled(),
                           passkeys_offered=twofa.passkey_possible(current_user),
                           totp_broken=twofa.totp_unreadable(current_user),
                           codes_left=twofa.recovery_codes_left(current_user),
                           keys=sorted(current_user.webauthn_credentials, key=lambda c: c.created_at or 0),
                           stepup_needed=not _factor_ok(), confirm_needed=_factor_ok() and not recently_confirmed(),
                           sessions=sessions.list_for(current_user), **extra)


def _factor_ok() -> bool:
    """Second factor confirmed in this login – or none set up yet (initial setup).

    Otherwise a session started on the internal network without a second factor could create its own
    factor and use it to sign in from outside."""
    return bool(session.get("mfa_ok")) or not current_user.has_2fa


def recently_confirmed() -> bool:
    """Signed in or confirmed (password or second factor) within the last RECENT_AUTH seconds?"""
    at = session.get(AUTH_AT_KEY)
    return isinstance(at, (int, float)) and 0 <= time.time() - at <= RECENT_AUTH


def may_manage() -> bool:
    """May this session add, replace or remove sign-in factors or generate new recovery codes?

    3.6.0: besides the second factor of this login, a recent confirmation is needed – a session left open (up to a
    week with "stay signed in") or a copied cookie must not be enough to add an own passkey or key."""
    return _factor_ok() and recently_confirmed()


def _stepup_msg() -> str:
    return _("Bitte bestätigen Sie zuerst Ihren zweiten Faktor (Authenticator-App, Sicherheitsschlüssel oder "
             "Wiederherstellungscode) – Sie haben sich in dieser Sitzung ohne ihn angemeldet.")


def _confirm_msg() -> str:
    return _("Bitte bestätigen Sie zuerst noch einmal, dass Sie es sind (Passwort oder zweiter Faktor). Änderungen "
             "an der Anmeldung sind nur bis 10 Minuten nach einer Bestätigung möglich.")


def _refuse_text() -> str:
    return _stepup_msg() if not _factor_ok() else _confirm_msg()


def _refuse_manage():
    flash(_refuse_text(), "warning")
    return redirect(url_for("security.settings"))


def _ad_password_ok(user: User, password: str) -> bool:
    """AD account: is the password correct and the account still allowed (and the same person) in AD?"""
    from ..ldap_auth import LDAPError, authenticate, ldap_enabled
    from .main import same_person
    if not ldap_enabled() or not password:
        return False
    try:
        info = authenticate(user.username, password)
    except LDAPError as exc:
        log.info("Confirmation of %s with the AD password failed: %s", personal(user.username), exc)
        return False
    return info is not None and info.role is not None and same_person(user, info)


@bp.route("/profil/sicherheit/bestaetigen", methods=["POST"])
@login_required
def stepup():
    """Confirm the running session again: with the password (local or AD) or with the second factor (the normal login
    step 2). Needed after signing in on the internal network without a second factor, and (3.6.0) for managing
    sign-in factors more than RECENT_AUTH seconds after the last sign-in or confirmation."""
    user = current_user._get_current_object()
    if request.form.get("modus") == "passwort":
        if not _factor_ok():          # signed in without the second factor: the password alone is not enough
            return _refuse_manage()
        key = f"reauth|{user.username.lower()}|{request.remote_addr}"
        if lockout.throttled(key) or _account_throttled(user):
            flash(_("Zu viele Fehlversuche. Bitte warten Sie einige Minuten."), "error")
            return redirect(url_for("security.settings"))
        password = request.form.get("password") or ""
        ok = (_ad_password_ok(user, password) if user.auth_source == "ldap"
              else user.check_password(password))
        if not ok:
            lockout.fail(key, user.username)
            log.info("Confirmation of %s with the password failed", personal(user.username))
            flash(_("Das Passwort ist falsch."), "error")
            return redirect(url_for("security.settings"))
        lockout.clear(key)
        session[AUTH_AT_KEY] = int(time.time())
        flash(_("Bestätigt. Sie können die Anmeldung jetzt 10 Minuten lang ändern."), "success")
        return redirect(url_for("security.settings"))
    if not user.has_2fa:
        return redirect(url_for("security.settings"))
    session["mfa_pending"] = {"uid": user.id, "remember": bool(session.get("stay")),
                              "next": url_for("security.settings"), "ts": time.time()}
    return redirect(url_for("security.challenge"))


@bp.route("/profil/sicherheit/sitzung/<int:record_id>/beenden", methods=["POST"])
@login_required
def session_end(record_id):
    """Sign out one other device (list "Angemeldete Geräte")."""
    if sessions.end_one(current_user._get_current_object(), record_id):
        flash(_("Das Gerät wurde abgemeldet."), "success")
    return redirect(url_for("security.settings"))


def _last_factor(kind: str, cred_id: int | None = None) -> bool:
    """Would removing it delete the last factor although 2FA is mandatory?"""
    if not twofa.required_for(current_user):
        return False
    keys = [c for c in current_user.webauthn_credentials if c.id != cred_id]
    totp = current_user.totp_enabled and kind != "totp"
    return not keys and not totp


@bp.route("/profil/sicherheit")
@login_required
def settings():
    return _render_settings()


@bp.route("/profil/sicherheit/app/einrichten", methods=["POST"])
@login_required
def totp_start():
    if not may_manage():
        return _refuse_manage()
    secret = twofa.new_totp_secret()
    session["totp_setup"] = twofa.encrypt(secret)
    session["totp_setup_at"] = int(time.time())
    uri = twofa.otpauth_uri(secret, current_user.username)
    return _render_settings(setup_secret=" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)),
                            setup_qr=twofa.qr_svg(uri), setup_uri=uri)


@bp.route("/profil/sicherheit/app/bestaetigen", methods=["POST"])
@login_required
def totp_confirm():
    # allowed when the setup was started with a recent confirmation (typing the code may take a moment)
    started = session.get("totp_setup_at")
    started_ok = isinstance(started, int) and 0 <= time.time() - started <= RECENT_AUTH
    if not (may_manage() or (_factor_ok() and started_ok)):
        return _refuse_manage()
    enc = session.get("totp_setup")
    secret = twofa.decrypt(enc) if enc else ""
    if not secret:
        flash(_("Die Einrichtung ist abgelaufen. Bitte neu starten."), "error")
        return redirect(url_for("security.settings"))
    step = twofa.check_totp(secret, form_str("code", 20))
    if step is None:
        flash(_("Der Code stimmt nicht. Uhrzeit von Handy und Server prüfen und den aktuellen Code eingeben."), "error")
        uri = twofa.otpauth_uri(secret, current_user.username)
        return _render_settings(setup_secret=" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)),
                                setup_qr=twofa.qr_svg(uri), setup_uri=uri)
    session.pop("totp_setup", None)
    session.pop("totp_setup_at", None)
    current_user.totp_secret = twofa.encrypt(secret)
    current_user.totp_enabled = True
    current_user.totp_last_step = step
    db.session.commit()
    session.pop("mfa_setup", None)
    session["mfa_ok"] = True   # the user has just confirmed the new factor
    codes = twofa.new_recovery_codes(current_user) if not twofa.recovery_codes_left(current_user) else None
    flash(_("Authenticator-App ist eingerichtet."), "success")
    return _render_settings(new_codes=codes)


@bp.route("/profil/sicherheit/app/entfernen", methods=["POST"])
@login_required
def totp_disable():
    if not may_manage():
        return _refuse_manage()
    if _last_factor("totp"):
        flash(_("Ein zweiter Faktor ist Pflicht. Richten Sie zuerst einen Sicherheitsschlüssel ein."), "error")
    elif not twofa.totp_unreadable(current_user) and not twofa.verify_user_totp(current_user, form_str("code", 20)):
        flash(_("Zum Entfernen bitte einen aktuellen Code aus der App eingeben."), "error")
    else:
        current_user.totp_enabled = False
        current_user.totp_secret = ""
        db.session.commit()
        flash(_("Authenticator-App entfernt."), "success")
    return redirect(url_for("security.settings"))


@bp.route("/profil/sicherheit/codes", methods=["POST"])
@login_required
def recovery_regenerate():
    if not current_user.has_2fa:
        abort(400)
    if not may_manage():
        return _refuse_manage()
    codes = twofa.new_recovery_codes(current_user)
    flash(_("Neue Wiederherstellungscodes erzeugt – die alten sind ungültig."), "success")
    return _render_settings(new_codes=codes)


@bp.route("/profil/sicherheit/schluessel/start", methods=["POST"])
@login_required
def key_begin():
    if not may_manage():
        return jsonify({"ok": False, "error": _refuse_text()}), 403
    payload = request.get_json(force=True, silent=True) or {}
    passkey = bool(payload.get("passkey")) and twofa.passkey_enabled()
    options, state = twofa.webauthn_register_begin(current_user, twofa.rp_id_for(request.host), passkey=passkey)
    session["webauthn_reg_state"] = state
    session["webauthn_reg_passkey"] = passkey
    session["webauthn_reg_ts"] = time.time()
    return jsonify({"ok": True, "options": options})


@bp.route("/profil/sicherheit/schluessel/speichern", methods=["POST"])
@login_required
def key_complete():
    state = session.pop("webauthn_reg_state", None)
    passkey = bool(session.pop("webauthn_reg_passkey", False))   # decided at the start, not by the browser
    started = session.pop("webauthn_reg_ts", 0)
    if not _factor_ok():
        return jsonify({"ok": False, "error": _stepup_msg()}), 403
    payload = request.get_json(force=True, silent=True) or {}
    # The start (key_begin) needed a recent confirmation; the registration must follow within PENDING_TTL and its
    # challenge counts only once (3.6.0: not again from an old copy of the session cookie)
    if (state is None or not isinstance(started, (int, float)) or not 0 <= time.time() - started <= PENDING_TTL
            or not twofa.consume_challenge(state)):
        return jsonify({"ok": False, "error": _("Registrierung abgelaufen.")}), 400
    try:
        twofa.webauthn_register_complete(current_user, twofa.rp_id_for(request.host), state,
                                         payload.get("credential") or {}, str(payload.get("name") or ""),
                                         passkey=passkey)
    except Exception as exc:  # noqa: BLE001 – details only in the log, never to the browser
        db.session.rollback()
        log.info("WebAuthn registration of %s failed: %s: %s", personal(current_user.username),
                 type(exc).__name__, str(exc)[:200])
        return jsonify({"ok": False, "error": _("Der Schlüssel konnte nicht registriert werden. Bitte versuchen Sie "
                                                "es noch einmal.")}), 400
    session.pop("mfa_setup", None)
    session["mfa_ok"] = True   # the new key was just used
    first = not twofa.recovery_codes_left(current_user)
    if first:
        # only encrypted into the (browser-readable) session cookie
        import json
        session["show_new_codes"] = twofa.encrypt(json.dumps(twofa.new_recovery_codes(current_user)))
    flash(_("Passkey hinzugefügt.") if passkey else _("Sicherheitsschlüssel hinzugefügt."), "success")
    return jsonify({"ok": True, "redirect": url_for("security.settings", neu="1" if first else None)})


@bp.route("/profil/sicherheit/schluessel/<int:cred_id>/entfernen", methods=["POST"])
@login_required
def key_delete(cred_id):
    cred = db.session.get(WebAuthnCredential, cred_id)
    if cred is None or cred.user_id != current_user.id:
        abort(404)
    if not may_manage():
        return _refuse_manage()
    if _last_factor("key", cred.id):
        flash(_("Ein zweiter Faktor ist Pflicht. Das ist Ihr letzter – richten Sie zuerst einen anderen ein."), "error")
    else:
        db.session.delete(cred)
        db.session.commit()
        flash(_("„{name}“ entfernt.", name=cred.name if cred.name and cred.name != "Sicherheitsschlüssel"
                                     else _("Sicherheitsschlüssel")), "success")
    return redirect(url_for("security.settings"))


@bp.before_app_request
def enforce_setup():
    """Users who need 2FA per policy must set it up before they can continue.

    Also: a session started on the internal network without a second factor is not valid from outside."""
    from .. import netzone
    if not current_user.is_authenticated or request.endpoint == "static":
        return None
    internal = netzone.is_internal()
    if session.get("mfa_skipped") and not internal and twofa.needed_outside(current_user):
        log.info("Session of %s without second factor (started internally) used from outside – sign in again",
                 personal(current_user.username))
        sessions.sign_out()
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": _("Bitte neu anmelden.")}), 401
        flash(_("Für den Zugriff von außen ist eine neue Anmeldung mit zweitem Faktor nötig."), "warning")
        return redirect(url_for("main.login", next=request.full_path if request.method == "GET" else None))
    if not twofa.must_set_up(current_user, internal):
        return None
    allowed = {"static", "main.logout", "main.set_language", "help.index", "security.settings", "security.totp_start", "security.totp_confirm",
               "security.key_begin", "security.key_complete", "security.stepup"}
    if request.endpoint in allowed:
        return None
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": _("Zweiter Faktor erforderlich.")}), 403
    return redirect(url_for("security.settings"))


@bp.app_context_processor
def inject_codes():
    from flask import has_request_context
    if not has_request_context():  # e.g. email templates in the background
        return {}
    enc = session.pop("show_new_codes", None) if request.args.get("neu") else None
    codes = None
    if enc:
        import json
        try:
            codes = json.loads(twofa.decrypt(enc) or "null")
        except ValueError:
            codes = None
    return {"pending_codes": codes} if codes else {}

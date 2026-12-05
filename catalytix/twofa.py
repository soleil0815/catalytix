"""Two-factor login: TOTP (authenticator app), security keys (WebAuthn/FIDO2,
e.g. YubiKey) and recovery codes.

* TOTP per RFC 6238 (SHA-1, 6 digits, 30 s) – compatible with Google/Microsoft Authenticator,
  Aegis, 2FAS, Bitwarden, Yubico Authenticator etc. Secrets are stored encrypted in the DB.
* WebAuthn via Yubico's "fido2" library. Works only over HTTPS (or localhost)
  and is bound to the domain under which the key was registered.
* Recovery codes: 10 one-time codes, stored only as hashes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import unicodedata
import json
import secrets
import struct
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from sqlalchemy.engine import CursorResult
from werkzeug.security import check_password_hash

from .models import (ROLE_ADMIN, ROLE_LIBRARIAN, UsedWebAuthnChallenge, User, WebAuthnCredential, db,
                     get_setting, hash_secret)

if TYPE_CHECKING:
    from fido2.server import Fido2Server
    from fido2.webauthn import AttestedCredentialData

TOTP_PERIOD = 30
TOTP_DIGITS = 6


# ---------------------------------------------------------------- Encryption

def _fernet() -> Fernet:
    key = hashlib.sha256(("totp-secret-key:" + current_app.config["SECRET_KEY"]).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return ""


# ---------------------------------------------------------------- TOTP

def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret_b32: str, counter: int) -> str:
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return str(code).zfill(TOTP_DIGITS)


def totp_now(secret_b32: str, at: float | None = None) -> str:
    return _hotp(secret_b32, int((at or time.time()) // TOTP_PERIOD))


def check_totp(secret_b32: str, code: str, last_step: int = 0, at: float | None = None, window: int = 1) -> int | None:
    """Checks a code (±window time steps). Returns the time step or None.

    Codes of an already used (or older) time step are rejected."""
    # convert digits from any script (e.g. Arabic keyboard) to 0–9, ignore everything else
    code = "".join(str(unicodedata.decimal(c)) for c in (code or "") if c.isdecimal())
    if len(code) != TOTP_DIGITS or not secret_b32:
        return None
    now = int((at or time.time()) // TOTP_PERIOD)
    for step in range(now - window, now + window + 1):
        if step > last_step and hmac.compare_digest(_hotp(secret_b32, step), code):
            return step
    return None


def otpauth_uri(secret_b32: str, account: str) -> str:
    from .branding import library_name
    issuer = library_name()           # unchanged default name in the user's language ("Library" in English)
    label = quote(f"{issuer}:{account}")
    return (f"otpauth://totp/{label}?secret={secret_b32}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}")


def qr_svg(data: str) -> str:
    import segno
    return segno.make(data, error="m").svg_inline(scale=5, border=2, dark="#1d2421", light="#ffffff")


def totp_unreadable(user: User) -> bool:
    """Authenticator app set up, but the secret is no longer readable (e.g. after a key change)."""
    return bool(user.totp_enabled and user.totp_secret and not decrypt(user.totp_secret))


def verify_user_totp(user: User, code: str) -> bool:
    if not user.totp_enabled:
        return False
    step = check_totp(decrypt(user.totp_secret), code, user.totp_last_step or 0)
    if step is None:
        return False
    # Atomic: only whoever consumes the time step first gets through – even with concurrent
    # requests in multiple threads/processes with the same code.
    from sqlalchemy import func, update
    res = cast(CursorResult[Any], db.session.execute(
        update(User).where(User.id == user.id, func.coalesce(User.totp_last_step, 0) < step)
        .values(totp_last_step=step).execution_options(synchronize_session=False)))
    db.session.commit()
    db.session.refresh(user)
    return res.rowcount == 1


# ---------------------------------------------------------------- Recovery codes

def new_recovery_codes(user: User, count: int = 10) -> list[str]:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["".join(secrets.choice(alphabet) for _ in range(4)) + "-" +
             "".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(count)]
    user.recovery_codes = json.dumps([hash_secret(c) for c in codes])
    db.session.commit()
    return codes


def recovery_codes_left(user: User) -> int:
    try:
        return len(json.loads(user.recovery_codes or "[]"))
    except ValueError:
        return 0


def use_recovery_code(user: User, code: str) -> bool:
    code = (code or "").strip().lower().replace(" ", "")
    if len(code) == 8:
        code = code[:4] + "-" + code[4:]
    from sqlalchemy import update
    for _attempt in range(5):
        old = user.recovery_codes or ""
        try:
            hashes = json.loads(old or "[]")
        except ValueError:
            return False
        match = next((h for h in hashes if check_password_hash(h, code)), None)
        if match is None:
            return False
        hashes.remove(match)
        # Atomic (compare-and-swap): only apply if the list is unchanged since it was read –
        # otherwise the same code could count twice with concurrent requests, or another
        # used code could reappear.
        res = cast(CursorResult[Any], db.session.execute(
            update(User).where(User.id == user.id, User.recovery_codes == old)
            .values(recovery_codes=json.dumps(hashes)).execution_options(synchronize_session=False)))
        db.session.commit()
        db.session.refresh(user)
        if res.rowcount == 1:
            return True
    return False


def reset_2fa(user: User) -> None:
    user.totp_enabled = False
    user.totp_secret = ""
    user.totp_last_step = 0
    user.recovery_codes = ""
    WebAuthnCredential.query.filter_by(user_id=user.id).delete()
    user.end_all_sessions()   # anyone possibly still logged in with the lost device gets logged out
    db.session.commit()


# ---------------------------------------------------------------- Policy

def internal_mode() -> str:
    """Rule on the internal network: same (as from outside), optional (not mandatory), skip (no prompt)."""
    mode = get_setting("mfa_internal")
    return mode if mode in ("same", "optional", "skip") else "same"


def needed_outside(user: User) -> bool:
    """Does this user need a second factor when accessing from outside?"""
    return bool(user.has_2fa or required_for(user))


def should_challenge(user: User, internal: bool) -> bool:
    """Prompt for the second factor at login?"""
    return bool(user.has_2fa) and not (internal and internal_mode() == "skip")


def must_set_up(user: User, internal: bool) -> bool:
    """Must the user set up a second factor now (policy)?"""
    if user.has_2fa or not required_for(user):
        return False
    return not (internal and internal_mode() in ("optional", "skip"))


def required_for(user: User) -> bool:
    policy = get_setting("mfa_policy") or "optional"
    if policy == "all":
        return True
    if policy == "librarians":
        return bool(user.role in (ROLE_LIBRARIAN, ROLE_ADMIN))
    if policy == "admins":
        return bool(user.role == ROLE_ADMIN)
    return False


# ---------------------------------------------------------------- WebAuthn

def rp_id_for(host: str) -> str:
    return (host or "").split(":")[0].strip("[]").lower()


def _server(rp_id: str) -> Fido2Server:
    from fido2.server import Fido2Server
    from fido2.webauthn import PublicKeyCredentialRpEntity
    return Fido2Server(PublicKeyCredentialRpEntity(id=rp_id, name=_rp_name()))


def _rp_name() -> str:
    from .branding import library_name
    return library_name()


def _cred_data(cred: WebAuthnCredential) -> AttestedCredentialData:
    from fido2.webauthn import AttestedCredentialData
    return AttestedCredentialData(base64.b64decode(cred.credential_data))


def user_handle(user: User) -> bytes:
    """WebAuthn user.id of an account: identifies the account of a passkey at sign-in (no name or e-mail)."""
    return f"user-{user.id}".encode()


def passkey_enabled() -> bool:
    return get_setting("passkey_login") in ("1", "true", "on", "yes")


def has_passkey(user: User) -> bool:
    return any(c.passkey for c in user.webauthn_credentials)


def passkey_possible(user: User) -> bool:
    """Could this account sign in with a passkey? Passkeys allowed, and for AD accounts a service account to check
    them in AD on every passkey sign-in (without one they are refused)."""
    if not passkey_enabled():
        return False
    if user.auth_source == "ldap":
        # 3.5.1: the sign-in also checks the immutable AD identifier – without one stored, no passkey
        return (get_setting("ldap_enabled") in ("1", "true", "on", "yes") and bool(get_setting("ldap_bind_dn"))
                and bool(user.ldap_guid))
    return True


def passkey_hint(user: User) -> bool:
    """Suggest a passkey on the overview? (Whether the device can do it is decided by the browser.)"""
    return passkey_possible(user) and not user.passkey_hint_off and not has_passkey(user)


class DuplicateCredential(ValueError):
    """The key/passkey is already registered (on this or another account)."""


CHALLENGE_KEEP = timedelta(hours=1)   # used challenges are remembered this long (states are valid for 5 minutes)


def consume_challenge(state: Any) -> bool:
    """Use the challenge of a WebAuthn state exactly once (3.6.0).

    The state (with the challenge) lives in the client-side session cookie; popping it from the session does not help
    against someone who sends an old copy of the cookie again. The hash of every challenge that was used is stored;
    a second use is refused – across all workers, through the primary key."""
    from sqlalchemy.exc import IntegrityError
    challenge = state.get("challenge") if isinstance(state, dict) else None
    if not isinstance(challenge, str) or not challenge:
        return False
    digest = hashlib.sha256(("webauthn-challenge:" + challenge).encode()).hexdigest()
    now = datetime.now()
    try:
        UsedWebAuthnChallenge.query.filter(UsedWebAuthnChallenge.expires_at < now).delete(
            synchronize_session=False)
        db.session.add(UsedWebAuthnChallenge(challenge_hash=digest, expires_at=now + CHALLENGE_KEEP))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False
    return True


def cleanup_challenges(now: datetime | None = None) -> int:
    n: int = UsedWebAuthnChallenge.query.filter(UsedWebAuthnChallenge.expires_at < (now or datetime.now())).delete(
        synchronize_session=False)
    db.session.commit()
    return n


def webauthn_register_begin(user: User, rp_id: str, passkey: bool = False) -> tuple[dict[str, Any], Any]:
    """passkey=True: stored on the device (discoverable) and only usable with fingerprint/face/PIN (user
    verification) – such a key signs in on its own, without a password. Otherwise a second factor."""
    from fido2.webauthn import PublicKeyCredentialUserEntity, ResidentKeyRequirement, UserVerificationRequirement
    existing = [_cred_data(c) for c in user.webauthn_credentials if c.rp_id == rp_id]
    # fido2's string enums: equal to (and serialized as) "required" / "discouraged"
    uv = UserVerificationRequirement.REQUIRED if passkey else UserVerificationRequirement.DISCOURAGED
    rk = ResidentKeyRequirement.REQUIRED if passkey else ResidentKeyRequirement.DISCOURAGED
    options, state = _server(rp_id).register_begin(
        PublicKeyCredentialUserEntity(id=user_handle(user), name=user.username, display_name=user.name),
        existing, user_verification=uv, resident_key_requirement=rk)
    return dict(options), state


def webauthn_register_complete(user: User, rp_id: str, state: Any, response: dict[str, Any], name: str,
                               passkey: bool = False) -> WebAuthnCredential:
    from fido2.utils import websafe_encode
    auth_data = _server(rp_id).register_complete(state, response)   # with UV "required" in the state: checked
    if passkey and not auth_data.is_user_verified():
        raise ValueError("passkey without user verification")
    cd = auth_data.credential_data
    if cd is None:   # cannot happen: register_complete() already checks that the credential data is present
        raise ValueError("registration without credential data")
    cred_id = websafe_encode(cd.credential_id)
    # 3.6.0: a credential ID belongs to exactly one account – passkey sign-in finds the account by it
    if WebAuthnCredential.query.filter(WebAuthnCredential.credential_id == cred_id).first() is not None:
        raise DuplicateCredential("credential ID already registered")
    default = "Passkey" if passkey else "Sicherheitsschlüssel"
    cred = WebAuthnCredential(user_id=user.id, rp_id=rp_id, name=(name or default)[:100],
                              credential_id=cred_id,
                              credential_data=base64.b64encode(bytes(cd)).decode(),
                              sign_count=auth_data.counter, passkey=bool(passkey))
    db.session.add(cred)
    db.session.commit()
    return cred


def webauthn_auth_begin(user: User, rp_id: str) -> tuple[dict[str, Any] | None, Any]:
    from fido2.webauthn import UserVerificationRequirement
    creds = [_cred_data(c) for c in user.webauthn_credentials if c.rp_id == rp_id]
    if not creds:
        return None, None
    options, state = _server(rp_id).authenticate_begin(creds, user_verification=UserVerificationRequirement.DISCOURAGED)
    return dict(options), state


def webauthn_auth_complete(user: User, rp_id: str, state: Any, response: dict[str, Any]) -> bool:
    from datetime import datetime

    from fido2.utils import websafe_encode
    from fido2.webauthn import AuthenticationResponse

    stored = [c for c in user.webauthn_credentials if c.rp_id == rp_id]
    if not stored:
        return False
    server = _server(rp_id)
    cred_data = server.authenticate_complete(state, [_cred_data(c) for c in stored], response)
    used = next(c for c in stored if c.credential_id == websafe_encode(cred_data.credential_id))
    parsed = AuthenticationResponse.from_dict(response)
    counter = parsed.response.authenticator_data.counter
    # clone detection: the counter must increase (0 = key without a counter, e.g. some passkeys)
    if counter and used.sign_count and counter <= used.sign_count:
        return False
    used.sign_count = counter
    used.last_used_at = datetime.now()
    db.session.commit()
    return True


# ---------------------------------------------------------------- Passkey sign-in (without a password)

def passkey_auth_begin(rp_id: str) -> tuple[dict[str, Any], Any]:
    """Options for "sign in with a passkey": no account named – the browser offers the passkeys it has for this
    address; fingerprint/face/PIN required."""
    from fido2.webauthn import UserVerificationRequirement
    options, state = _server(rp_id).authenticate_begin(None, user_verification=UserVerificationRequirement.REQUIRED)
    return dict(options), state


def passkey_auth_complete(rp_id: str, state: Any, response: dict[str, Any]) -> User | None:
    """The account of a valid passkey sign-in, or None. Checks: a key registered as passkey for this address, the
    account it belongs to (user handle), signature and user verification (fido2, from the state) and the
    counter (clone detection)."""
    from datetime import datetime

    from fido2.utils import websafe_encode
    from fido2.webauthn import AuthenticationResponse

    parsed = AuthenticationResponse.from_dict(response)
    cred_id = websafe_encode(parsed.raw_id)
    found = WebAuthnCredential.query.filter_by(credential_id=cred_id, rp_id=rp_id, passkey=True).limit(2).all()
    if len(found) != 1:     # unknown – or (registered before 3.6.0) the same ID on two accounts: never guess
        return None
    stored = found[0]
    handle = parsed.response.user_handle
    if handle is not None and handle != user_handle(stored.user):
        return None
    _server(rp_id).authenticate_complete(state, [_cred_data(stored)], response)   # raises if invalid
    if not parsed.response.authenticator_data.is_user_verified():
        return None
    counter = parsed.response.authenticator_data.counter
    if counter and stored.sign_count and counter <= stored.sign_count:
        return None
    stored.sign_count = counter
    stored.last_used_at = datetime.now()
    db.session.commit()
    owner: User = stored.user
    return owner

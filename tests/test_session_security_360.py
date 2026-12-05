"""3.6.0: server-side session records (sign-out ends copies of the cookie), one-time WebAuthn challenges and a recent
confirmation for managing sign-in factors."""
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CATALYTIX_DATA_DIR", tempfile.mkdtemp(prefix="catalytix-test-"))

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from fido2.cose import ES256  # noqa: E402
from fido2.utils import sha256, websafe_decode, websafe_encode  # noqa: E402
from fido2.webauthn import (Aaguid, AttestationObject, AttestedCredentialData, AuthenticatorData,  # noqa: E402
                            CollectedClientData)
from flask import g  # noqa: E402

from test_app import BaseCase  # noqa: E402

from catalytix import sessions, twofa  # noqa: E402
from catalytix.ldap_auth import LDAPError, LDAPUser  # noqa: E402
from catalytix.models import (LoginAttempt, UsedWebAuthnChallenge, User, UserSession, WebAuthnCredential,  # noqa: E402
                              db, get_setting, set_setting)
from catalytix.views import security  # noqa: E402

ORIGIN = "http://localhost"
RP_ID = "localhost"


class SoftKey:
    """A software authenticator (P-256): builds real registration and assertion responses as a browser would send
    them, so the server's fido2 checks run for real."""

    def __init__(self, counter=0):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.counter = counter
        self.user_handle = b""

    def _client_data(self, kind, challenge):
        return CollectedClientData.create(type=kind, challenge=websafe_decode(challenge), origin=ORIGIN)

    def create(self, options):
        pk = options["publicKey"]
        self.user_handle = websafe_decode(pk["user"]["id"])
        cd = self._client_data("webauthn.create", pk["challenge"])
        cred = AttestedCredentialData.create(Aaguid.NONE, self.cred_id,
                                             ES256.from_cryptography_key(self.key.public_key()))
        flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV | AuthenticatorData.FLAG.AT
        auth = AuthenticatorData.create(sha256(RP_ID.encode()), flags, self.counter, bytes(cred))
        att = AttestationObject.create("none", auth, {})
        return {"id": websafe_encode(self.cred_id), "rawId": websafe_encode(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": websafe_encode(bytes(cd)), "attestationObject": websafe_encode(bytes(att))},
                "clientExtensionResults": {}}

    def get(self, options):
        pk = options["publicKey"]
        cd = self._client_data("webauthn.get", pk["challenge"])
        flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV
        auth = AuthenticatorData.create(sha256(RP_ID.encode()), flags, self.counter)
        sig = self.key.sign(bytes(auth) + cd.hash, ec.ECDSA(hashes.SHA256()))
        return {"id": websafe_encode(self.cred_id), "rawId": websafe_encode(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": websafe_encode(bytes(cd)), "authenticatorData": websafe_encode(bytes(auth)),
                             "signature": websafe_encode(sig), "userHandle": websafe_encode(self.user_handle)},
                "clientExtensionResults": {}}


class Base(BaseCase):
    """The test app context stays pushed during requests, so Flask's g (where Flask-Login keeps the user) would carry
    over from one request to the next – fresh() forgets it, as a new request on a real server does."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_user("admin", "admin")
        self.anna = self.make_user("anna")

    def fresh(self):
        for k in ("_login_user", sessions._G_KEY):
            g.pop(k, None)

    def get(self, url, client=None, **kw):
        self.fresh()
        return (client or self.c).get(url, **kw)

    def post(self, url, client=None, **kw):
        self.fresh()
        return (client or self.c).post(url, **kw)

    def sign_in(self, name="anna", client=None):
        self.post("/login", client=client, data={"username": name, "password": "geheim123"})

    def signed_in(self, client=None):
        return self.get("/profil", client=client).status_code == 200

    def copy_cookie(self, client=None):
        """A second browser with a copy of the session cookie."""
        other = self.app.test_client()
        other.set_cookie("session", (client or self.c).get_cookie("session").value)
        return other

    def age_session(self, seconds):
        """Pretend the sign-in (or confirmation) was this long ago."""
        with self.c.session_transaction() as s:
            s[security.AUTH_AT_KEY] = int(time.time()) - seconds


# ---------------------------------------------------------------- 1: server-side session records
class SessionRecordTests(Base):
    def test_sign_in_creates_hashed_record(self):
        self.sign_in()
        recs = UserSession.query.filter_by(user_id=self.anna.id).all()
        self.assertEqual(len(recs), 1)
        with self.c.session_transaction() as s:
            token = s[sessions.SID_KEY]
        self.assertNotIn(token, recs[0].token_hash)          # only the hash is stored
        self.assertEqual(len(recs[0].token_hash), 64)

    def test_logout_makes_copied_cookie_invalid(self):
        self.sign_in()
        copy = self.copy_cookie()
        self.assertTrue(self.signed_in(copy))                # the copy works while the session runs
        self.post("/logout")
        self.assertFalse(self.signed_in())
        self.assertFalse(self.signed_in(copy))               # … and no longer after signing out
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 0)

    def test_record_deleted_elsewhere_ends_session(self):
        self.sign_in()
        UserSession.query.delete()
        db.session.commit()
        self.assertFalse(self.signed_in())

    def test_cookie_with_record_of_other_user_refused(self):
        self.sign_in("anna")
        other = self.app.test_client()
        self.sign_in("admin", client=other)
        with other.session_transaction() as s:
            admin_sid = s[sessions.SID_KEY]
        with self.c.session_transaction() as s:
            s[sessions.SID_KEY] = admin_sid
        self.assertFalse(self.signed_in())

    def test_logout_everywhere_keeps_this_device_only(self):
        self.sign_in()
        phone = self.app.test_client()
        self.sign_in(client=phone)
        copy = self.copy_cookie()
        self.post("/abmelden-ueberall")
        self.assertTrue(self.signed_in())
        self.assertFalse(self.signed_in(phone))
        self.assertFalse(self.signed_in(copy))               # the old cookie of this device does not come back
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 1)

    def test_password_change_ends_other_records(self):
        self.sign_in()
        phone = self.app.test_client()
        self.sign_in(client=phone)
        self.post("/profil", data={"current": "geheim123", "new": "neues-passwort1", "new2": "neues-passwort1"})
        self.assertTrue(self.signed_in())
        self.assertFalse(self.signed_in(phone))
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 1)

    def test_reset_2fa_and_admin_lock_end_records(self):
        self.sign_in()
        twofa.reset_2fa(self.anna)
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 0)
        self.assertFalse(self.signed_in())
        self.sign_in()
        admin = self.app.test_client()
        self.sign_in("admin", client=admin)
        self.post(f"/admin/benutzer/{self.anna.id}", client=admin,
                  data={"username": "anna", "display_name": "Anna", "role": "reader"})   # "active" unchecked
        self.assertFalse(db.session.get(User, self.anna.id).active)
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 0)

    def test_retire_and_delete_end_records(self):
        from catalytix.retention import delete_user
        from catalytix.views.main import retire_account
        self.sign_in()
        retire_account(self.anna)
        db.session.commit()
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 0)
        bob = self.make_user("bob")
        self.sign_in("bob")
        self.assertEqual(UserSession.query.filter_by(user_id=bob.id).count(), 1)
        delete_user(bob)
        db.session.commit()
        self.assertEqual(UserSession.query.count(), 0)

    def test_idle_sign_out_deletes_record(self):
        self.sign_in()
        with self.c.session_transaction() as s:
            s["seen_at"] = int(time.time()) - 13 * 3600
        self.assertFalse(self.signed_in())
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 0)

    def test_last_seen_written_only_every_few_minutes(self):
        self.sign_in()
        rec = UserSession.query.filter_by(user_id=self.anna.id).one()
        old = datetime.now() - timedelta(seconds=60)
        rec.last_seen_at = old
        db.session.commit()
        self.get("/")
        db.session.refresh(rec)
        self.assertEqual(rec.last_seen_at, old)              # 1 minute: not written
        rec.last_seen_at = datetime.now() - timedelta(seconds=sessions.TOUCH_SECONDS + 5)
        db.session.commit()
        self.get("/")
        db.session.refresh(rec)
        self.assertGreater(rec.last_seen_at, datetime.now() - timedelta(seconds=30))

    def test_stale_record_refused_and_cleaned_up(self):
        self.sign_in()
        UserSession.query.update({UserSession.last_seen_at: datetime.now() - timedelta(hours=170)})
        db.session.commit()
        self.assertFalse(self.signed_in())
        self.sign_in()
        UserSession.query.update({UserSession.last_seen_at: datetime.now() - timedelta(hours=170)})
        db.session.commit()
        self.assertEqual(sessions.cleanup(), 1)

    def test_daily_job_cleans_up(self):
        from catalytix import retention
        db.session.add(UserSession(token_hash="a" * 64, user_id=self.anna.id,
                                   last_seen_at=datetime.now() - timedelta(days=9)))
        db.session.add(UsedWebAuthnChallenge(challenge_hash="b" * 64, expires_at=datetime.now() - timedelta(hours=1)))
        db.session.commit()
        retention.run_daily()
        self.assertEqual(UserSession.query.count(), 0)
        self.assertEqual(UsedWebAuthnChallenge.query.count(), 0)

    def test_list_and_end_other_device(self):
        self.sign_in()
        phone = self.app.test_client()
        self.sign_in(client=phone)
        page = self.get("/profil/sicherheit").get_data(as_text=True)
        self.assertIn("data-session-list", page)
        self.assertIn("Dieses Gerät", page)
        self.assertIn("Anderes Gerät", page)
        with phone.session_transaction() as s:
            phone_sid = s[sessions.SID_KEY]
        rec = UserSession.query.filter_by(token_hash=sessions._hash(phone_sid)).one()
        self.post(f"/profil/sicherheit/sitzung/{rec.id}/beenden")
        self.assertFalse(self.signed_in(phone))
        self.assertTrue(self.signed_in())

    def test_cannot_end_someone_elses_session(self):
        admin = self.app.test_client()
        self.sign_in("admin", client=admin)
        rec = UserSession.query.filter_by(user_id=self.admin.id).one()
        self.sign_in()
        self.post(f"/profil/sicherheit/sitzung/{rec.id}/beenden")
        self.assertTrue(self.signed_in(admin))

    def test_restore_clears_records(self):
        import sqlite3
        from pathlib import Path
        from catalytix import backup
        folder = Path(tempfile.mkdtemp())
        src, target = folder / "backup.db", folder / "restored.db"
        con = sqlite3.connect(src)
        con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, auth_epoch INTEGER)")
        con.execute("CREATE TABLE user_sessions (id INTEGER PRIMARY KEY, user_id INTEGER)")
        con.execute("INSERT INTO users VALUES (1, 5)")
        con.execute("INSERT INTO user_sessions (user_id) VALUES (1)")    # a session signed out after the backup
        con.commit()
        con.close()
        with mock.patch.object(backup, "find_backup", return_value=src), \
                mock.patch.object(backup, "_integrity_ok", return_value=True), \
                mock.patch.object(backup, "database_file", return_value=target):
            backup.restore_backup("catalytix-x.db")
        con = sqlite3.connect(target)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0], 0)
        self.assertEqual(con.execute("SELECT auth_epoch FROM users").fetchone()[0], 6)
        con.close()

    def test_diagnostics_lists_tables_and_setting(self):
        from catalytix import diagnostics
        self.assertIn("user_sessions", diagnostics.TABLES)
        self.assertIn("webauthn_used_challenges", diagnostics.TABLES)
        self.assertIn(sessions.LEGACY_SETTING, diagnostics.PLAIN)


class LegacySessionTests(Base):
    """Sessions from 3.5.x have no record: taken over once instead of signing everybody out."""

    def legacy_cookie(self):
        self.sign_in()
        with self.c.session_transaction() as s:
            token = s.pop(sessions.SID_KEY)
        UserSession.query.filter_by(token_hash=sessions._hash(token)).delete()
        db.session.commit()

    def test_legacy_cookie_keeps_working_and_gets_record(self):
        self.legacy_cookie()
        self.assertEqual(UserSession.query.count(), 0)
        self.assertTrue(self.signed_in())
        self.assertEqual(UserSession.query.filter_by(user_id=self.anna.id).count(), 1)
        with self.c.session_transaction() as s:
            self.assertIn(sessions.SID_KEY, s)
        self.assertTrue(self.signed_in())
        self.assertEqual(UserSession.query.count(), 1)       # attached once, not on every request
        self.post("/logout")                                 # and from now on signing out ends it
        self.assertFalse(self.signed_in())

    def test_legacy_cookie_refused_after_window(self):
        self.legacy_cookie()
        set_setting(sessions.LEGACY_SETTING, str(int(time.time()) - sessions.LEGACY_WINDOW - 10))
        db.session.commit()
        self.assertFalse(self.signed_in())

    def test_legacy_cookie_refused_after_logout_everywhere(self):
        self.legacy_cookie()
        copy = self.copy_cookie()
        self.anna.end_all_sessions()
        db.session.commit()
        self.assertFalse(self.signed_in(copy))

    def test_window_starts_at_first_start(self):
        set_setting(sessions.LEGACY_SETTING, "")
        db.session.commit()
        sessions.mark_upgrade()
        first = get_setting(sessions.LEGACY_SETTING)
        self.assertTrue(first.isdigit())
        sessions.mark_upgrade()
        self.assertEqual(get_setting(sessions.LEGACY_SETTING), first)


# ---------------------------------------------------------------- 2: one-time WebAuthn challenges
class PasskeyFlowBase(Base):
    def register(self, key, passkey=True):
        r = self.post("/profil/sicherheit/schluessel/start", json={"passkey": passkey})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return self.post("/profil/sicherheit/schluessel/speichern",
                         json={"credential": key.create(r.get_json()["options"]), "name": "Laptop"})


class ChallengeReplayTests(PasskeyFlowBase):
    def setUp(self):
        super().setUp()
        set_setting("passkey_login", "1")
        db.session.commit()
        self.key = SoftKey(counter=0)      # counter 0 (like many passkeys): only the challenge stops a replay
        self.sign_in()
        r = self.register(self.key)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.post("/logout")

    def test_real_passkey_sign_in_works(self):
        r = self.post("/login/passkey/start", json={})
        r = self.post("/login/passkey/pruefen", json={"credential": self.key.get(r.get_json()["options"])})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(self.signed_in())

    def test_replayed_passkey_assertion_rejected(self):
        r = self.post("/login/passkey/start", json={})
        old_cookie = self.c.get_cookie("session").value       # the cookie with the challenge, kept by an attacker
        assertion = self.key.get(r.get_json()["options"])
        r = self.post("/login/passkey/pruefen", json={"credential": assertion})
        self.assertEqual(r.status_code, 200)
        self.post("/logout")
        attacker = self.app.test_client()
        attacker.set_cookie("session", old_cookie)
        r = self.post("/login/passkey/pruefen", client=attacker, json={"credential": assertion})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])
        self.assertFalse(self.signed_in(attacker))

    def test_replayed_second_step_rejected(self):
        self.sign_in()          # 2FA now on (the passkey): password, then the key as second step
        r = self.post("/login/2fa/schluessel/start", json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        old_cookie = self.c.get_cookie("session").value
        assertion = self.key.get(r.get_json()["options"])
        r = self.post("/login/2fa/schluessel/pruefen", json=assertion)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.post("/logout")
        attacker = self.app.test_client()
        attacker.set_cookie("session", old_cookie)
        r = self.post("/login/2fa/schluessel/pruefen", client=attacker, json=assertion)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(self.signed_in(attacker))

    def test_registration_challenge_used_once(self):
        self.sign_in()
        self.post("/login/2fa/schluessel/start", json={})
        with mock.patch.object(twofa, "webauthn_auth_complete", return_value=True):
            self.post("/login/2fa/schluessel/pruefen", json={})
        second = SoftKey()
        r = self.post("/profil/sicherheit/schluessel/start", json={"passkey": False})
        old_cookie = self.c.get_cookie("session").value
        cred = second.create(r.get_json()["options"])
        self.assertEqual(self.post("/profil/sicherheit/schluessel/speichern",
                                   json={"credential": cred, "name": "B"}).status_code, 200)
        WebAuthnCredential.query.filter_by(name="B").delete()
        db.session.commit()
        self.c.set_cookie("session", old_cookie)
        r = self.post("/profil/sicherheit/schluessel/speichern", json={"credential": cred, "name": "B"})
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(WebAuthnCredential.query.filter_by(name="B").first())

class DuplicateCredentialTests(PasskeyFlowBase):
    def test_consume_challenge(self):
        state = {"challenge": "abc"}
        self.assertTrue(twofa.consume_challenge(state))
        self.assertFalse(twofa.consume_challenge(state))
        self.assertFalse(twofa.consume_challenge({}))
        self.assertFalse(twofa.consume_challenge(None))
        row = UsedWebAuthnChallenge.query.one()
        self.assertNotIn("abc", row.challenge_hash)
        row.expires_at = datetime.now() - timedelta(seconds=1)
        db.session.commit()
        self.assertEqual(twofa.cleanup_challenges(), 1)

    def test_same_credential_id_on_second_account_refused(self):
        key = SoftKey()
        self.sign_in("anna")
        self.assertEqual(self.register(key).status_code, 200)
        self.post("/logout")
        self.sign_in("admin")
        r = self.register(key)     # the same credential ID (e.g. a crafted response) for another account
        self.assertEqual(r.status_code, 400)
        self.assertEqual(WebAuthnCredential.query.count(), 1)

    def test_ambiguous_credential_not_used_for_sign_in(self):
        for user in (self.anna, self.admin):
            db.session.add(WebAuthnCredential(user_id=user.id, rp_id=RP_ID, credential_id="dup", credential_data="x",
                                              passkey=True))
        db.session.commit()
        resp = {"id": "dup", "rawId": websafe_encode(websafe_decode("dup")), "type": "public-key",
                "response": {"clientDataJSON": "", "authenticatorData": "", "signature": ""}}
        with mock.patch("fido2.webauthn.AuthenticationResponse.from_dict") as parsed:
            parsed.return_value.raw_id = websafe_decode("dup")
            self.assertIsNone(twofa.passkey_auth_complete(RP_ID, {"challenge": "x"}, resp))

    def test_error_details_not_sent_to_browser(self):
        self.sign_in()
        self.post("/profil/sicherheit/schluessel/start", json={})
        with mock.patch.object(twofa, "webauthn_register_complete", side_effect=ValueError("secret detail 42")), \
                self.assertLogs("catalytix.views.security", "INFO") as logs:
            r = self.post("/profil/sicherheit/schluessel/speichern", json={"credential": {}, "name": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("secret detail", r.get_data(as_text=True))
        self.assertIn("ValueError", "\n".join(logs.output))


# ---------------------------------------------------------------- 3: recent confirmation for managing factors
class RecentConfirmationTests(PasskeyFlowBase):
    def test_add_passkey_right_after_sign_in_allowed(self):
        self.sign_in()
        self.assertEqual(self.register(SoftKey()).status_code, 200)

    def test_add_passkey_11_minutes_after_sign_in_needs_confirmation(self):
        self.sign_in()
        self.age_session(11 * 60)
        r = self.post("/profil/sicherheit/schluessel/start", json={"passkey": True})
        self.assertEqual(r.status_code, 403)
        self.assertIn("10 Minuten", r.get_json()["error"])
        page = self.get("/profil/sicherheit").get_data(as_text=True)
        self.assertIn("data-confirm-needed", page)
        # wrong password: still refused, counted as a failed attempt
        before = LoginAttempt.query.count()
        self.post("/profil/sicherheit/bestaetigen", data={"modus": "passwort", "password": "falsch"})
        self.assertEqual(LoginAttempt.query.count(), before + 1)
        self.assertEqual(self.post("/profil/sicherheit/schluessel/start", json={}).status_code, 403)
        # correct password: allowed again
        self.post("/profil/sicherheit/bestaetigen", data={"modus": "passwort", "password": "geheim123"})
        self.assertEqual(self.register(SoftKey()).status_code, 200)

    def test_other_actions_need_confirmation_too(self):
        self.sign_in()
        self.age_session(11 * 60)
        self.post("/profil/sicherheit/app/einrichten")
        with self.c.session_transaction() as s:
            self.assertNotIn("totp_setup", s)
        db.session.add(WebAuthnCredential(user_id=self.anna.id, rp_id=RP_ID, credential_id="k1", credential_data="x"))
        db.session.commit()
        with self.c.session_transaction() as s:
            s["mfa_ok"] = True
        cred = WebAuthnCredential.query.one()
        self.post(f"/profil/sicherheit/schluessel/{cred.id}/entfernen")
        self.assertIsNotNone(db.session.get(WebAuthnCredential, cred.id))
        before = self.anna.recovery_codes
        self.post("/profil/sicherheit/codes")
        db.session.refresh(self.anna)
        self.assertEqual(self.anna.recovery_codes, before)

    def test_totp_confirm_allowed_shortly_after_authorized_start(self):
        self.sign_in()
        self.age_session(9 * 60)
        self.post("/profil/sicherheit/app/einrichten")
        with self.c.session_transaction() as s:
            secret = twofa.decrypt(s["totp_setup"])
        self.age_session(12 * 60)                           # typing the code took a while
        self.post("/profil/sicherheit/app/bestaetigen", data={"code": twofa.totp_now(secret)})
        db.session.refresh(self.anna)
        self.assertTrue(self.anna.totp_enabled)

    def test_second_factor_confirms_too(self):
        secret = twofa.new_totp_secret()
        self.anna.totp_secret = twofa.encrypt(secret)
        self.anna.totp_enabled = True
        db.session.commit()
        self.sign_in()
        self.post("/login/2fa", data={"code": twofa.totp_now(secret)})
        self.age_session(11 * 60)
        self.assertEqual(self.post("/profil/sicherheit/schluessel/start", json={}).status_code, 403)
        self.anna.totp_last_step = 0
        db.session.commit()
        r = self.post("/profil/sicherheit/bestaetigen")
        self.assertIn("/login/2fa", r.headers["Location"])
        self.post("/login/2fa", data={"code": twofa.totp_now(secret)})
        self.assertEqual(self.post("/profil/sicherheit/schluessel/start", json={}).status_code, 200)
        self.assertTrue(self.signed_in())

    def test_password_alone_not_enough_without_second_factor_of_this_login(self):
        self.sign_in()          # signed in without a second factor (e.g. internal network) …
        db.session.add(WebAuthnCredential(user_id=self.anna.id, rp_id=RP_ID, credential_id="k1", credential_data="x"))
        db.session.commit()     # … but the account has one
        self.age_session(11 * 60)
        self.post("/profil/sicherheit/bestaetigen", data={"modus": "passwort", "password": "geheim123"})
        r = self.post("/profil/sicherheit/schluessel/start", json={})
        self.assertEqual(r.status_code, 403)
        self.assertIn("zweiten Faktor", r.get_json()["error"])
        self.assertTrue(self.signed_in())

    def test_ad_account_confirms_with_ad_password(self):
        for k, v in {"ldap_enabled": "1", "ldap_server": "dc1.firma.local", "ldap_base_dn": "DC=firma,DC=local"}.items():
            set_setting(k, v)
        ad = User(username="mmuster", display_name="Max", role="reader", auth_source="ldap", ldap_guid="g-1")
        db.session.add(ad)
        db.session.commit()
        info = LDAPUser(username="mmuster", dn="CN=Max,DC=firma,DC=local", display_name="Max", role="reader",
                        guid="g-1")
        with mock.patch("catalytix.views.main.authenticate", return_value=info):
            self.sign_in("mmuster")
        self.age_session(11 * 60)
        with mock.patch("catalytix.ldap_auth.authenticate", side_effect=LDAPError("invalid credentials")):
            self.post("/profil/sicherheit/bestaetigen", data={"modus": "passwort", "password": "falsch"})
        self.assertEqual(self.post("/profil/sicherheit/schluessel/start", json={}).status_code, 403)
        with mock.patch("catalytix.ldap_auth.authenticate", return_value=info) as auth:
            self.post("/profil/sicherheit/bestaetigen", data={"modus": "passwort", "password": "richtig"})
        auth.assert_called_once_with("mmuster", "richtig")
        self.assertEqual(self.post("/profil/sicherheit/schluessel/start", json={}).status_code, 200)

    def test_dashboard_inline_passkey_only_when_recent(self):
        set_setting("passkey_login", "1")
        db.session.commit()
        self.sign_in()
        self.assertIn("data-passkey-register>", self.get("/").get_data(as_text=True))
        self.age_session(11 * 60)
        page = self.get("/").get_data(as_text=True)
        self.assertNotIn("data-passkey-register>", page)
        self.assertIn("/profil/sicherheit#passkey", page)


if __name__ == "__main__":
    unittest.main()

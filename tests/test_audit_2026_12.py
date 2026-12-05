"""Code audit December 2026 (3.5.3): one test per confirmed finding – each fails on 3.5.2."""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CATALYTIX_DATA_DIR", tempfile.mkdtemp(prefix="catalytix-test-"))

from flask import g  # noqa: E402

from catalytix import create_app, diagnostics, lockout, retention  # noqa: E402
from catalytix.models import (Book, DiagAlias, DirectoryPerson, Group, Loan, LoginAttempt, MailLog, User, db,  # noqa: E402
                              get_setting, set_setting)
from test_app import BaseCase  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class Base(BaseCase):
    def signed_in_as(self, client):
        """Who the client's session belongs to (None = signed out). The test app context is shared between
        clients, so the user cached by Flask-Login is dropped first."""
        g.pop("_login_user", None)
        r = client.get("/profil")
        g.pop("_login_user", None)
        if r.status_code != 200:
            return None
        m = re.search(r'name="display_name" value="([^"]*)"', r.get_data(as_text=True))
        return m.group(1) if m else "?"

    def sign_in(self, client, name, pw="geheim123"):
        g.pop("_login_user", None)
        r = client.post("/login", data={"username": name, "password": pw})
        g.pop("_login_user", None)
        return r


class SessionOfDeletedAccountTests(Base):
    """Up to 3.5.x SQLite reused the ID of the newest account after it was deleted – its old session must not become
    valid for the next new account. Since 3.6.0 the IDs are not reused at all (AUTOINCREMENT, test_logic_360); the
    random session generation stays as a second defence and is tested here with an ID reused on purpose."""

    def test_new_account_with_reused_id_does_not_inherit_old_session(self):
        self.make_user("admin", "admin")
        old = self.make_user("praktikant", "librarian")
        stolen = self.app.test_client()
        self.sign_in(stolen, "praktikant")
        self.assertIsNotNone(self.signed_in_as(stolen))
        old_id = old.id
        retention.delete_user(old)
        db.session.commit()
        self.assertGreater(self.make_user("chefin", "admin").id, old_id)    # 3.6.0: no reuse
        new = User(id=old_id, username="chefin2", role="admin", auth_source="local")   # like a reused ID
        new.set_password("geheim123")
        db.session.add(new)
        db.session.commit()
        self.assertIsNone(self.signed_in_as(stolen))

    def test_new_accounts_start_with_a_random_session_generation(self):
        epochs = {self.make_user(f"u{i}").auth_epoch for i in range(5)}
        self.assertNotIn(0, epochs)
        self.assertGreater(len(epochs), 1)
        self.assertTrue(all(0 < e < 2 ** 31 - 1000 for e in epochs))


class RegistrationGroupTests(Base):
    def test_deleting_the_registration_group_clears_the_setting(self):
        self.make_user("admin", "admin")
        grp = Group(name="Gaeste")
        db.session.add(grp)
        db.session.commit()
        set_setting("registration_group_id", str(grp.id))
        db.session.commit()
        self.login("admin")
        self.c.post(f"/admin/gruppen/{grp.id}/loeschen")
        self.assertEqual(get_setting("registration_group_id"), "")
        # a new group that gets the same ID does not become the group for strangers
        new = Group(name="Lehrerzimmer")
        db.session.add(new)
        db.session.commit()
        self.assertNotEqual(get_setting("registration_group_id"), str(new.id))


class AdminPasswordUnlockTests(Base):
    def test_new_password_from_admin_lifts_the_sign_in_lock(self):
        self.make_user("admin", "admin")
        reader = self.make_user("leser")
        for _ in range(60):
            db.session.add(LoginAttempt(key="leser|10.0.10.5", username=lockout.norm("leser"), ip="10.0.10.5"))
        db.session.commit()
        self.assertTrue(LoginAttempt.query.filter_by(username="leser").count())
        self.login("admin")
        r = self.c.post(f"/admin/benutzer/{reader.id}", data={
            "username": "leser", "display_name": "Leser", "role": "reader", "active": "1",
            "password": "ganz-neues-passwort"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LoginAttempt.query.filter_by(username="leser").count(), 0)


class DeleteUserTests(Base):
    def test_mail_log_of_the_person_is_deleted_with_the_account(self):
        u = self.make_user("vic")
        u.email = "vic@firma.local"
        other = self.make_user("other")
        db.session.add_all([MailLog(kind="loan", to_addr="vic@firma.local", subject="Ausgeliehen: Momo", user_id=u.id),
                            MailLog(kind="loan", to_addr="o@firma.local", subject="Ausgeliehen: Faust", user_id=other.id)])
        db.session.commit()
        retention.delete_user(u)
        db.session.commit()
        self.assertEqual([m.subject for m in MailLog.query.all()], ["Ausgeliehen: Faust"])

    def test_placeholders_forget_the_real_value(self):
        u = self.make_user("erika.muster")
        u.email = "erika@firma.local"
        keep = self.make_user("bleibt")
        db.session.add(DirectoryPerson(username_key="ad.person", username="ad.person", display_name="AD Person", email="ad.person@firma.local"))
        set_setting("mail_from", "bibliothek@firma.local")
        db.session.commit()
        an = diagnostics.Anonymizer()
        an.learn()
        an.save()
        alias = DiagAlias.query.filter_by(kind="user", real="erika.muster").one().alias
        retention.delete_user(u)
        db.session.commit()
        reals = {(a.kind, a.real) for a in DiagAlias.query}
        self.assertNotIn(("user", "erika.muster"), reals)
        self.assertNotIn(("mail", "erika@firma.local"), reals)
        self.assertIn(("user", keep.username), reals)
        self.assertIn(("user", "ad.person"), reals)
        self.assertNotIn("erika", diagnostics.mapping_csv())
        self.assertEqual(diagnostics.lookup("erika"), [])
        # the placeholder stays reserved: a new person never gets the deleted person's placeholder
        an = diagnostics.Anonymizer()
        self.assertNotEqual(an.alias("user", "neu.person"), alias)
        # removing the AD cache also forgets the cached people
        from catalytix import people
        people.clear_cache()
        self.assertNotIn(("user", "ad.person"), {(a.kind, a.real) for a in DiagAlias.query})
        # addresses from the settings keep their placeholder
        diagnostics.prune_aliases()
        an = diagnostics.Anonymizer()
        an.learn()
        an.save()
        an.alias("mail", "bibliothek@firma.local")
        an.save()
        diagnostics.prune_aliases()
        db.session.commit()
        self.assertIn(("mail", "bibliothek@firma.local"), {(a.kind, a.real) for a in DiagAlias.query})


class PlaceholderPruneTests(Base):
    def test_shared_placeholder_does_not_block_deleting(self):
        a, b = self.make_user("anna"), self.make_user("bert")
        db.session.add_all([DiagAlias(kind="user", real="anna", alias="BENUTZER-005"),
                            DiagAlias(kind="user", real="bert", alias="BENUTZER-005")])
        db.session.commit()
        retention.delete_user(a)
        db.session.commit()
        retention.delete_user(b)
        db.session.commit()
        self.assertEqual(User.query.count(), 0)
        self.assertEqual(DiagAlias.query.count(), 2)

    def test_ad_name_from_the_dn_is_forgotten(self):
        u = self.make_user("mmuster")
        u.auth_source = "ldap"
        u.ldap_dn = "CN=Muster\\, Max,OU=Lehrer,DC=firma,DC=local"
        u.display_name = "Max Muster"
        db.session.commit()
        an = diagnostics.Anonymizer()
        an.learn()
        an.save()
        self.assertTrue(DiagAlias.query.filter_by(kind="name").count())
        retention.delete_user(u)
        db.session.commit()
        self.assertFalse([a.real for a in DiagAlias.query.filter_by(kind="name")
                          if not a.real.startswith(diagnostics.FORGOTTEN)])

    def test_addresses_from_text_keep_their_placeholder(self):
        u = self.make_user("weg")
        an = diagnostics.Anonymizer()
        first = an.alias("mail", "extern@example.org")
        an.save()
        retention.delete_user(u)
        db.session.commit()
        diagnostics.prune_aliases()
        db.session.commit()
        self.assertEqual(diagnostics.Anonymizer().alias("mail", "extern@example.org"), first)


class DeleteUserRaceTests(unittest.TestCase):
    """File-based SQLite: a checkout committed by another request between the check and the delete."""

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        self.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False,
                               "SQLALCHEMY_DATABASE_URI": "sqlite:///" + self.path})
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.ctx.pop()

    def test_open_loan_is_never_deleted_with_the_account(self):
        u = User(username="x", display_name="X", role="reader", auth_source="local")
        u.set_password("y" * 12)
        b = Book(title="B", copies=1)
        db.session.add_all([u, b])
        db.session.commit()
        uid, bid = u.id, b.id
        real = retention.archive_loans
        inserted = []

        def interleave(ids):
            con = sqlite3.connect(self.path, timeout=0.3)
            try:
                con.execute("INSERT INTO loans (book_id, user_id, loaned_at, due_at, extensions, note) "
                            "VALUES (?, ?, '2026-12-01 10:00:00', '2026-12-30', 0, '')", (bid, uid))
                con.commit()
                inserted.append(True)
            except sqlite3.OperationalError:
                pass       # the desk waits for the delete (database locked) – correct
            finally:
                con.close()
            return real(ids)

        with mock.patch.object(retention, "archive_loans", interleave):
            try:
                retention.delete_user(u)
                db.session.commit()
            except Exception:  # noqa: BLE001
                db.session.rollback()
        con = sqlite3.connect(self.path)
        loans = con.execute("select count(*) from loans").fetchone()[0]
        con.close()
        self.assertTrue(not inserted or loans == 1, "an open loan was deleted together with the account")


class RestoreEndsSessionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        os.environ["CATALYTIX_BACKUP_DIR"] = str(self.tmp / "sicherungen")
        self.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False,
                               "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.tmp / 'catalytix.db'}"})
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.ctx.pop()
        os.environ.pop("CATALYTIX_BACKUP_DIR", None)

    def test_restore_does_not_bring_back_ended_sessions(self):
        from catalytix import backup
        u = User(username="leser", display_name="Leser", role="reader", auth_source="local")
        u.set_password("geheim12345")
        db.session.add(u)
        db.session.commit()
        before = u.auth_epoch
        snap = backup.create_backup("-manuell")
        u.end_all_sessions()            # "sign out everywhere" after the backup
        db.session.commit()
        backup.restore_backup(snap.name)
        u = User.query.filter_by(username="leser").one()
        self.assertGreater(u.auth_epoch, before)


class DeskMessageTests(Base):
    def test_not_found_and_ambiguous_have_different_messages(self):
        self.make_user("bib", "librarian")
        self.make_user("anna.meier")
        self.make_user("anna.schulz")
        self.login("bib")
        self.c.get("/sprache/en")
        self.c.post("/sprache/en")
        r = self.c.get("/theke?benutzer=zzzz", follow_redirects=True).get_data(as_text=True)
        self.assertIn("Nobody found for", r)
        r = self.c.get("/theke?benutzer=anna", follow_redirects=True).get_data(as_text=True)
        self.assertIn("Several people match", r)


class FormKeepsInputTests(Base):
    def test_new_user_form_keeps_input_after_an_error(self):
        self.make_user("admin", "admin")
        self.make_user("vergeben")
        grp = Group(name="Team A")
        db.session.add(grp)
        db.session.commit()
        self.login("admin")
        r = self.c.post("/admin/benutzer/neu", data={
            "username": "vergeben", "display_name": "Neue Person", "email": "neu@firma.local",
            "role": "librarian", "password": "langes-passwort", "groups": [str(grp.id)], "active": "1"})
        html = r.get_data(as_text=True)
        self.assertIn('value="Neue Person"', html)
        self.assertIn('value="neu@firma.local"', html)
        self.assertRegex(html, r'value="librarian"\s+selected')
        self.assertRegex(html, rf'name="groups" value="{grp.id}"\s+checked')
        self.assertEqual(User.query.filter_by(display_name="Neue Person").count(), 0)

    def test_new_group_form_keeps_input_after_an_error(self):
        self.make_user("admin", "admin")
        db.session.add(Group(name="Team A"))
        db.session.commit()
        self.login("admin")
        r = self.c.post("/admin/gruppen/neu", data={"name": "team a", "description": "Lange Beschreibung"})
        self.assertIn("Lange Beschreibung", r.get_data(as_text=True))


class MaintenanceTabTests(Base):
    def test_update_check_button_and_date_in_english(self):
        self.make_user("admin", "admin")
        set_setting("update_check_result", json.dumps({"checked": "2026-12-04T23:48:48", "ok": True,
                                                       "latest": "3.5.2", "url": ""}))
        db.session.commit()
        self.login("admin")
        self.c.post("/sprache/en")
        html = self.c.get("/admin/einstellungen?bereich=wartung").get_data(as_text=True)
        self.assertIn("Check now", html)
        self.assertNotIn("Review now", html)
        self.assertNotIn("2026-12-04 23:48:48", html)
        self.assertNotIn("2026-12-04T23:48:48", html)


class PageTests(Base):
    def test_skip_link_and_linked_user_names(self):
        self.make_user("admin", "admin")
        leser = self.make_user("leser")
        self.login("admin")
        html = self.c.get("/admin/benutzer").get_data(as_text=True)
        self.assertIn('class="skip-link" href="#main"', html)
        self.assertIn('id="main"', html)
        self.assertIn(f'href="/admin/benutzer/{leser.id}">Leser</a>', html)

    def test_switching_off_reservations_asks_first(self):
        self.make_user("admin", "admin")
        self.login("admin")
        html = self.c.get("/admin/einstellungen?bereich=ausleihe").get_data(as_text=True)
        self.assertRegex(html, r'name="reservations_enabled"[^>]*data-confirm-off=')
        js = (ROOT / "catalytix/static/js/app.js").read_text()
        self.assertIn("data-confirm-off", js)
        self.assertIn("dataset.sentAt", js)        # double-submit guard

    def test_desk_rows_wrap_on_phones(self):
        tpl = (ROOT / "catalytix/templates/loans/desk.html").read_text()
        self.assertEqual(tpl.count('class="list-row stack-sm"'), 2)
        css = (ROOT / "catalytix/static/css/app.css").read_text()
        self.assertRegex(css, r"@media \(max-width: 560px\) \{\s*\.list-row\.stack-sm \{ flex-wrap: wrap")


class ToolingTests(unittest.TestCase):
    def test_update_help_does_not_print_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("docker", "docker-compose"):
                f = Path(tmp) / name
                f.write_text("#!/bin/sh\nexit 0\n")
                f.chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}")
            r = subprocess.run(["sh", str(ROOT / "update.sh"), "--help"], cwd=tmp, env=env,
                               capture_output=True, text=True)
        self.assertIn("update.sh", r.stdout)
        self.assertNotIn("set -eu", r.stdout)

    def test_highest_release_ignores_drafts(self):
        ci = (ROOT / "tools/ci.sh").read_text()
        self.assertIn("gh release list --limit 1000 --exclude-drafts --exclude-pre-releases", ci)

    def test_zap_rules_have_reasons(self):
        rows = [r for r in (ROOT / ".zap/rules.tsv").read_text().splitlines() if r and not r.startswith("#")]
        self.assertTrue(rows)
        for row in rows:
            rule, action, reason = row.split("\t")
            self.assertTrue(rule.isdigit(), row)
            self.assertEqual(action, "IGNORE")
            self.assertGreater(len(reason), 40)


if __name__ == "__main__":
    unittest.main()

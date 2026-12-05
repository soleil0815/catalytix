"""3.6.0: findings of the independent review of the merged feature branch – each test fails before its fix."""
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_session_security_360 import Base, UserSession, db, sessions  # noqa: E402

from catalytix import create_app, isbn as isbnlib  # noqa: E402
from catalytix.models import Book, ensure_sqlite_autoincrement  # noqa: E402


class LegacySessionLogoutTests(Base):
    def test_signing_out_of_a_taken_over_session_ends_copies_of_the_old_cookie(self):
        self.sign_in()
        with self.c.session_transaction() as s:          # turn it into a 3.5.x session (no token, no record)
            token = s.pop(sessions.SID_KEY)
        UserSession.query.filter_by(token_hash=sessions._hash(token)).delete()
        db.session.commit()
        stolen = self.copy_cookie()                      # copied before the update
        self.assertTrue(self.signed_in())                # owner's browser is taken over
        self.post("/logout")
        self.assertFalse(self.signed_in())
        self.assertFalse(self.signed_in(stolen))

    def test_normal_logout_keeps_other_devices(self):
        other = self.app.test_client()
        self.sign_in()
        self.sign_in(client=other)
        self.post("/logout")
        self.assertTrue(self.signed_in(other))


class DeviceListTests(Base):
    def test_devices_signed_out_for_inactivity_are_not_listed(self):
        from catalytix.models import User
        other = self.app.test_client()
        self.sign_in(client=other)
        self.sign_in()
        old, cur = sorted(UserSession.query.all(), key=lambda r: r.id)
        user = db.session.get(User, cur.user_id)
        self.assertEqual(len(sessions.list_for(user)), 2)
        old.last_seen_at = datetime.now() - timedelta(days=3)    # far beyond the default 12 h
        db.session.commit()
        self.assertEqual([r["id"] for r in sessions.list_for(user)], [cur.id])
        self.assertFalse(hasattr(sessions, "end_others"))


class IsbnFieldErrorTests(Base):
    def test_invalid_isbn_is_marked_at_the_isbn_field(self):
        self.sign_in("admin")
        r = self.post("/buecher/neu", data={"title": "T", "isbn": "3161484101", "copies": "1"})
        html = r.get_data(as_text=True)
        self.assertIn('id="err-isbn"', html)
        self.assertNotIn('id="err-location"', html)
        self.assertRegex(html, r'name="isbn"[^>]*aria-invalid="true"')
        self.assertEqual(Book.query.count(), 0)


class IsbnSearchTests(Base):
    def test_books_stored_by_older_versions_are_found_by_their_isbn10(self):
        # up to 3.5.x a mistyped ISBN-10 was stored as ISBN-13 with a recomputed check digit
        db.session.add(Book(title="Altbestand", isbn="9783161484100", copies=1))
        db.session.commit()
        self.assertIn("9783161484100", isbnlib.search_forms("3161484101"))
        self.assertEqual(isbnlib.search_forms("316148410X"), ["9783161484100"])
        self.sign_in("admin")
        r = self.get("/api/katalog?q=3161484101")
        self.assertIn("Altbestand", r.get_data(as_text=True))
        r = self.get("/?q=3161484101")
        self.assertIn("Altbestand", r.get_data(as_text=True))


class AutoincrementBusyTests(unittest.TestCase):
    def test_locked_database_does_not_stop_the_start(self):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False, "SQLALCHEMY_DATABASE_URI": "sqlite:///" + path})
        with app.app_context():
            db.create_all()
            con = sqlite3.connect(path)        # make "users" look like an old table without AUTOINCREMENT
            sql = con.execute("SELECT sql FROM sqlite_master WHERE name='users'").fetchone()[0]
            con.close()
            self.assertIn("AUTOINCREMENT", sql.upper())
            db.session.remove()
            db.engine.dispose()
            con = sqlite3.connect(path)
            con.execute("PRAGMA writable_schema=ON")
            con.execute("UPDATE sqlite_master SET sql = replace(sql, 'AUTOINCREMENT', '') WHERE name='users'")
            con.commit()
            con.close()
            blocker = sqlite3.connect(path, timeout=0.1)
            blocker.execute("BEGIN IMMEDIATE")
            try:
                db.engine.dispose()
                with db.engine.connect() as c:          # short busy timeout for the test
                    c.exec_driver_sql("PRAGMA busy_timeout=100")
                self.assertEqual(ensure_sqlite_autoincrement(), [])
            finally:
                blocker.rollback()
                blocker.close()
            db.session.remove()
            db.engine.dispose()


class DomainRootTests(unittest.TestCase):
    def test_domain_root_is_linear_and_unchanged(self):
        import time
        from catalytix.ldap_auth import domain_root
        self.assertEqual(domain_root("CN=Muster\\, Max,OU=Lehrer, dc = firma,DC=local"), "dc = firma,DC=local")
        self.assertEqual(domain_root("OU=x"), "")
        start = time.monotonic()
        domain_root("dc=" + ",dc=" * 20000 + "!")
        self.assertLess(time.monotonic() - start, 0.5)


if __name__ == "__main__":
    unittest.main()

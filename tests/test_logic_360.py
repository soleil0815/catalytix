"""3.6.0 (December audit): SQLite never reuses user/group IDs (AUTOINCREMENT, also for existing databases),
a copy held for a person counts as available for them everywhere, ISBN check digits are validated when saving,
and small fixes (log counts, dashboard tile for group librarians)."""
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CATALYTIX_DATA_DIR", tempfile.mkdtemp(prefix="catalytix-test-"))

from sqlalchemy import event  # noqa: E402

from test_dbversion import Base as DbBase, set_stamp  # noqa: E402
from test_people import PW, Base as PeopleBase  # noqa: E402

from catalytix import __version__, isbn as isbnlib, models, reservations  # noqa: E402
from catalytix.models import (Book, Group, Loan, Reservation, User, db, held_book_ids,  # noqa: E402
                              set_setting)


# ---------------------------------------------------------------- 1. SQLite AUTOINCREMENT

@contextmanager
def old_schema():
    """Create tables like versions up to 3.5.x did: users/groups without AUTOINCREMENT, no rebuild at start."""
    tables = (User.__table__, Group.__table__)
    for t in tables:
        t.dialect_kwargs["sqlite_autoincrement"] = False
    try:
        with mock.patch("catalytix.models.ensure_sqlite_autoincrement", return_value=[]):
            yield
    finally:
        for t in tables:
            t.dialect_kwargs["sqlite_autoincrement"] = True


def master(path):
    con = sqlite3.connect(path)
    try:
        return {(r[0], r[1]): r[2] for r in con.execute("SELECT type, name, sql FROM sqlite_master")}
    finally:
        con.close()


def pragmas(path, table):
    con = sqlite3.connect(path)
    try:
        idx = []
        for _s, name, unique, origin, partial in con.execute(f'PRAGMA index_list("{table}")').fetchall():
            cols = [r[2] for r in con.execute(f'PRAGMA index_info("{name}")')]
            idx.append((name, unique, origin, partial, cols))
        return {"cols": con.execute(f'PRAGMA table_info("{table}")').fetchall(),
                "fks": con.execute(f'PRAGMA foreign_key_list("{table}")').fetchall(),
                "idx": sorted(idx, key=repr)}
    finally:
        con.close()


def sql_of(path, table):
    return master(path)[("table", table)]


class AutoincrementTests(DbBase):
    def make_old(self, extra_column=True):
        """Old-style database with data: 3 users (newest deleted later), 2 groups, memberships, a book and a loan."""
        with old_schema():
            app = self.app()
        with app.app_context():
            g1, g2 = Group(name="IT"), Group(name="Verwaltung")
            users = [User(username=f"u{i}", role="reader") for i in range(1, 4)]
            users[0].groups.append(g1)
            users[2].groups.append(g2)
            db.session.add_all([g1, g2, *users])
            db.session.flush()
            book = Book(title="Faust", copies=1, group=g1, created_by_id=users[0].id)
            db.session.add(book)
            db.session.flush()
            holder = min(users, key=lambda u: u.id)       # not the newest account (deleted in a test)
            db.session.add(Loan(book_id=book.id, user_id=holder.id, due_at=date.today()))
            db.session.commit()
            db.session.remove()
            db.engine.dispose()
        con = sqlite3.connect(self.db)
        if extra_column:   # like a column added by ensure_columns of an older version (ALTER TABLE with DEFAULT)
            con.execute("ALTER TABLE users ADD COLUMN legacy_flag VARCHAR(5) DEFAULT 'ja' NOT NULL")
            con.execute("ALTER TABLE groups ADD COLUMN legacy_note TEXT DEFAULT ''")
        con.commit()
        con.close()
        self.assertNotIn("AUTOINCREMENT", sql_of(self.db, "users"))
        self.assertNotIn("AUTOINCREMENT", sql_of(self.db, "groups"))

    def test_new_database_has_autoincrement(self):
        self.app()
        for t in ("users", "groups"):
            self.assertIn("AUTOINCREMENT", sql_of(self.db, t))

    def test_old_database_is_rebuilt_and_keeps_schema_and_data(self):
        self.make_old()
        before = master(self.db)
        before_p = {t: pragmas(self.db, t) for t in ("users", "groups")}
        con = sqlite3.connect(self.db)
        data_before = {t: con.execute(f'SELECT * FROM "{t}" ORDER BY 1, 2').fetchall()
                       for t in ("users", "groups", "user_groups", "books", "loans")}
        con.close()
        with self.assertLogs("catalytix", "INFO") as logs:
            self.app()
        self.assertTrue(any("users now never reuses IDs" in m for m in logs.output))
        after = master(self.db)
        for t in ("users", "groups"):
            self.assertIn("AUTOINCREMENT", after[("table", t)])
            self.assertEqual(pragmas(self.db, t), before_p[t])          # columns, defaults, NOT NULL, indexes, FKs
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        self.assertEqual(changed, {("table", "users"), ("table", "groups"), ("table", "sqlite_sequence")})
        con = sqlite3.connect(self.db)
        try:
            for t, rows in data_before.items():
                self.assertEqual(con.execute(f'SELECT * FROM "{t}" ORDER BY 1, 2').fetchall(), rows, t)
            self.assertEqual(dict(con.execute("SELECT name, seq FROM sqlite_sequence")), {"users": 3, "groups": 2})
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            # The legacy default still applies
            con.execute("INSERT INTO users (username, role, active, email_notifications, self_registered, "
                        "email_verified, pending_approval, totp_enabled, totp_last_step, auth_epoch, language, "
                        "group_bound, passkey_hint_off) VALUES ('roh', 'reader', 1, 1, 0, 1, 0, 0, 0, 1, '', 0, 0)")
            self.assertEqual(con.execute("SELECT legacy_flag FROM users WHERE username = 'roh'").fetchone()[0], "ja")
            con.rollback()
        finally:
            con.close()

    def test_deleted_newest_ids_are_not_reused(self):
        self.make_old(extra_column=False)
        app = self.app()
        with app.app_context():
            newest = User.query.order_by(User.id.desc()).first()
            group = Group.query.order_by(Group.id.desc()).first()
            uid, gid = newest.id, group.id
            self.assertEqual(uid, 3)
            db.session.delete(newest)
            db.session.delete(group)
            db.session.commit()
            u = User(username="neu", role="reader")
            g = Group(name="Neu")
            db.session.add_all([u, g])
            db.session.commit()
            self.assertEqual((u.id, g.id), (uid + 1, gid + 1))         # without AUTOINCREMENT: 3 and 2 again
            # ON DELETE CASCADE of loans and user_groups still works (their FKs point to the rebuilt table)
            holder = Loan.query.one().user_id
            db.session.execute(db.text("DELETE FROM users WHERE id = :i"), {"i": holder})
            db.session.commit()
            self.assertEqual(db.session.execute(db.text("SELECT COUNT(*) FROM user_groups WHERE user_id = :i"),
                                                {"i": holder}).scalar(), 0)
            self.assertEqual(Loan.query.count(), 0)
            db.session.remove()
            db.engine.dispose()

    def test_idempotent(self):
        self.make_old()
        self.app()
        first = master(self.db)
        with mock.patch("catalytix.models._autoincrement_ddl") as ddl:
            self.app()
        ddl.assert_not_called()
        self.assertEqual(master(self.db), first)

    def test_rebuild_runs_after_the_update_backup(self):
        self.make_old()
        set_stamp(self.db, "3.5.3" if __version__ != "3.5.3" else "3.5.2")
        self.app()
        names = self.backups_named(rf"-vor-{re.escape(__version__)}\.db$")
        self.assertEqual(len(names), 1)
        backup = self.backups / names[0]
        self.assertNotIn("AUTOINCREMENT", sql_of(backup, "users"))    # backup = state before the rebuild
        self.assertIn("AUTOINCREMENT", sql_of(self.db, "users"))

    def test_mismatch_rolls_back_everything(self):
        self.make_old()
        before = master(self.db)
        calls = iter([{"a": 1}, {"a": 2}])
        with mock.patch("catalytix.models._sqlite_schema_snapshot", side_effect=lambda *a: next(calls)), \
                self.assertLogs("catalytix.models", "WARNING") as logs:
            app = self.app()
        self.assertIn("nothing changed", "\n".join(logs.output))
        self.assertEqual(master(self.db), before)
        with app.app_context():            # pooled connection has foreign keys on again
            raw = db.engine.raw_connection()
            try:
                self.assertEqual(raw.driver_connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            finally:
                raw.close()
            db.engine.dispose()
        self.app()                         # next start tries again and succeeds
        self.assertIn("AUTOINCREMENT", sql_of(self.db, "users"))

    def test_ddl_rewrite(self):
        f = models._autoincrement_ddl
        self.assertEqual(f("CREATE TABLE users (\n\tid INTEGER NOT NULL, \n\tx TEXT, \n\tPRIMARY KEY (id)\n)",
                           "users", "n"),
                         'CREATE TABLE "n" (\n\tid INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n\tx TEXT\n)')
        self.assertEqual(f('CREATE TABLE "groups" (id INTEGER NOT NULL PRIMARY KEY, name TEXT)', "groups", "n"),
                         'CREATE TABLE "n" (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name TEXT)')
        self.assertIsNone(f("CREATE TABLE users (uid INTEGER, PRIMARY KEY (uid))", "users", "n"))
        self.assertIsNone(f("CREATE TABLE other (id INTEGER NOT NULL, PRIMARY KEY (id))", "users", "n"))

    def test_not_for_other_databases(self):
        self.app()
        app = self.app()
        with app.app_context(), mock.patch.object(type(db.engine.dialect), "name", "postgresql"), \
                mock.patch.object(db.engine, "raw_connection") as raw:
            self.assertEqual(models.ensure_sqlite_autoincrement(), [])
        raw.assert_not_called()


# ---------------------------------------------------------------- 2. Held copies count for their person

class HeldCopyTests(PeopleBase):
    def setUp(self):
        super().setUp()
        set_setting("reservations_enabled", "1")
        db.session.commit()
        mock.patch("catalytix.mailer.notify_reservation_ready").start()
        self.addCleanup(mock.patch.stopall)
        self.leser = User.query.filter_by(username="leser").one()
        self.anna = User.query.filter_by(username="anna").one()
        self.bib = User.query.filter_by(username="bib").one()
        # Faust (1 copy): was lent, returned and is now held for "leser"
        db.session.add(Reservation(book_id=self.book.id, user_id=self.leser.id, status="ready",
                                   ready_at=datetime.now(), hold_until=date.today() + timedelta(days=7)))
        db.session.commit()
        self.assertEqual(self.book.available, 0)
        self.assertEqual(self.book.available_for(self.leser), 1)

    def login(self, name):
        self.c.post("/logout")
        self.c.post("/login", data={"username": name, "password": PW})

    def page(self, url):
        return self.c.get(url).get_data(as_text=True)

    def titles(self, url):
        return set(re.findall(r'<div class="t">([^<]*)</div>', self.page(url)))

    def test_catalog_badge(self):
        self.login("leser")
        self.assertIn("für Sie zurückgelegt", self.page("/buecher"))
        self.assertIn("für Sie zurückgelegt", self.page("/"))              # dashboard "Neu im Bestand"
        self.assertIn("für Sie zurückgelegt", self.page(f"/buecher/{self.book.id}"))
        self.login("anna")
        html = self.page("/buecher")
        self.assertNotIn("für Sie zurückgelegt", html)
        self.assertIn(">zurückgelegt<", html)

    def test_status_filters(self):
        self.login("leser")
        self.assertIn("Faust", self.titles("/buecher?status=verfuegbar"))
        self.assertNotIn("Faust", self.titles("/buecher?status=ausgeliehen"))
        self.login("anna")
        self.assertNotIn("Faust", self.titles("/buecher?status=verfuegbar"))
        self.assertIn("Faust", self.titles("/buecher?status=ausgeliehen"))

    def test_filter_with_other_loans(self):
        """2 copies: one lent to anna, one held for leser → for leser available (and still "ausgeliehen")."""
        self.book.copies = 2
        db.session.add(Loan(book_id=self.book.id, user_id=self.anna.id, due_at=date.today() + timedelta(days=5)))
        db.session.commit()
        self.login("leser")
        self.assertIn("Faust", self.titles("/buecher?status=verfuegbar"))
        self.assertIn("Faust", self.titles("/buecher?status=ausgeliehen"))
        self.login("bib")
        self.assertNotIn("Faust", self.titles("/buecher?status=verfuegbar"))

    def test_catalog_suggestions(self):
        self.login("leser")
        item = self.c.get("/api/katalog?q=Faust").get_json()["results"][0]
        self.assertEqual((item["available"], item["held_for_you"]), (1, True))
        self.login("anna")
        item = self.c.get("/api/katalog?q=Faust").get_json()["results"][0]
        self.assertEqual((item["available"], item["held_for_you"]), (0, False))

    def test_desk_search_for_the_borrower(self):
        db.session.add(Book(title="Faust II", copies=0))
        db.session.commit()
        self.login("bib")
        res = self.c.get("/api/bestand?q=Faust&benutzer=leser").get_json()["results"]
        self.assertEqual(res[0]["title"], "Faust")                         # useful for leser: ranked first
        self.assertEqual(res[0]["available"], 1)
        res = self.c.get("/api/bestand?q=Faust&benutzer=anna").get_json()["results"]
        self.assertEqual({r["title"]: r["available"] for r in res}["Faust"], 0)
        html = self.page("/theke?code=Faust&benutzer=leser")
        self.assertIn("1 von 1 frei", html)
        html = self.page("/theke?code=Faust&benutzer=anna")
        self.assertNotIn("1 von 1 frei", html)

    def test_held_book_ids(self):
        self.assertEqual(held_book_ids(self.leser), {self.book.id})
        self.assertEqual(held_book_ids(self.anna), set())
        self.assertEqual(held_book_ids(None), set())

    def test_catalog_queries_do_not_grow_with_books(self):
        def count(n_books):
            for i in range(n_books):
                b = Book(title=f"Band {i:02d}", copies=1)
                db.session.add(b)
                db.session.flush()
                db.session.add(Reservation(book_id=b.id, user_id=self.anna.id, status="ready",
                                           hold_until=date.today()))
            db.session.commit()
            statements = []
            listener = lambda *a: statements.append(a[2])  # noqa: E731
            event.listen(db.engine, "before_cursor_execute", listener)
            try:
                self.page("/buecher")
                self.page("/")
            finally:
                event.remove(db.engine, "before_cursor_execute", listener)
            return len(statements)
        self.login("leser")
        few = count(2)
        many = count(10)
        self.assertEqual(few, many)


# ---------------------------------------------------------------- 3. ISBN check digits

class IsbnTests(PeopleBase):
    VALID10, VALID13 = "3-16-148410-X", "9783161484100"
    BAD10, BAD13 = "3-16-148410-0", "9783161484101"

    def form(self, **kw):
        data = {"title": "Neu", "copies": "1", "isbn": ""}
        data.update(kw)
        return data

    def test_to_isbn13_keeps_invalid_isbn10(self):
        self.assertEqual(isbnlib.to_isbn13(self.VALID10), self.VALID13)
        self.assertEqual(isbnlib.to_isbn13(self.BAD10), "3161484100")

    def test_for_storage(self):
        f = isbnlib.for_storage
        self.assertEqual(f(""), ("", True))
        self.assertEqual(f(self.VALID10), (self.VALID13, True))
        self.assertEqual(f(self.BAD13), (self.BAD13, False))
        self.assertEqual(f("ISBN ---"), ("ISBN ---", False))
        self.assertEqual(f("123", previous="123"), ("123", True))           # unchanged old value stays
        self.assertEqual(f("124", previous="123"), ("124", False))

    def test_create_rejects_invalid_and_keeps_input(self):
        for bad in (self.BAD10, self.BAD13):
            html = self.c.post("/buecher/neu", data=self.form(isbn=bad)).get_data(as_text=True)
            self.assertIn("keine gültige ISBN", html)
            self.assertIn(f'value="{bad}"', html)
        self.assertIsNone(Book.query.filter_by(title="Neu").first())
        self.c.post("/buecher/neu", data=self.form(isbn=self.VALID10))
        self.assertEqual(Book.query.filter_by(title="Neu").one().isbn, self.VALID13)

    def test_edit_keeps_existing_invalid_isbn(self):
        self.book.isbn = "1234567890"            # stored by an older version
        db.session.commit()
        r = self.c.post(f"/buecher/{self.book.id}/bearbeiten", data=self.form(title="Faust I", isbn="1234567890"))
        self.assertEqual(r.status_code, 302)
        db.session.refresh(self.book)
        self.assertEqual((self.book.title, self.book.isbn), ("Faust I", "1234567890"))
        html = self.c.post(f"/buecher/{self.book.id}/bearbeiten",
                           data=self.form(title="Faust II", isbn=self.BAD13)).get_data(as_text=True)
        self.assertIn("keine gültige ISBN", html)
        db.session.rollback()        # in operation the request's session ends with a rollback (tests share it)
        self.assertEqual((self.book.title, self.book.isbn), ("Faust I", "1234567890"))

    def test_quick_add_api(self):
        r = self.c.post("/api/buecher", json={"title": "Schnell", "isbn": self.BAD13})
        self.assertEqual(r.status_code, 400)
        self.assertIn("keine gültige ISBN", r.get_json()["error"])
        self.assertIsNone(Book.query.filter_by(title="Schnell").first())
        r = self.c.post("/api/buecher", json={"title": "Schnell", "isbn": self.VALID10})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(Book.query.filter_by(title="Schnell").one().isbn, self.VALID13)

    def test_lookup_does_not_search_invalid(self):
        with mock.patch("catalytix.isbn.lookup") as lookup:
            r = self.c.get(f"/api/isbn/{self.BAD10.replace('-', '')}")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Prüfziffer", r.get_json()["error"])
        lookup.assert_not_called()

    def test_new_texts_are_translated(self):
        import json
        from pathlib import Path
        en = json.loads((Path(__file__).resolve().parent.parent / "catalytix" / "translations" / "en.json")
                        .read_text(encoding="utf-8"))
        for key in ("„{isbn}“ ist keine gültige ISBN – Prüfziffer stimmt nicht.", "für Sie zurückgelegt",
                    "Aktive Benutzer Ihrer Gruppen"):
            self.assertTrue(en.get(key), key)


# ---------------------------------------------------------------- 4. Small fixes

class SmallFixTests(PeopleBase):
    def test_cleanup_unverified_counts_only_deleted(self):
        from catalytix.mailer import cleanup_unverified
        old = datetime.now() - timedelta(days=8)
        a = User(username="alt1", self_registered=True, email_verified=False, active=False, created_at=old)
        b = User(username="alt2", self_registered=True, email_verified=False, active=False, created_at=old)
        db.session.add_all([a, b])
        db.session.flush()
        db.session.add(Loan(book_id=self.book.id, user_id=b.id, due_at=date.today()))   # kept: open loan
        db.session.commit()
        with self.assertLogs("catalytix.mailer", "INFO") as logs:
            self.assertEqual(cleanup_unverified(), 1)
        self.assertIn("1 unconfirmed registration(s) deleted", "\n".join(logs.output))
        self.assertIsNotNone(User.query.filter_by(username="alt2").first())

    def test_expire_due_logs_expired_count(self):
        set_setting("reservations_enabled", "1")
        leser = User.query.filter_by(username="leser").one()
        db.session.add(Reservation(book_id=self.book.id, user_id=leser.id, status="ready",
                                   hold_until=date.today() - timedelta(days=1)))
        db.session.commit()
        with mock.patch("catalytix.reservations._close", return_value=False), \
                self.assertNoLogs("catalytix.reservations", "INFO"):
            reservations.expire_due()                 # closed elsewhere in the meantime: nothing to report
        with mock.patch("catalytix.mailer.notify_reservation_ready"), \
                self.assertLogs("catalytix.reservations", "INFO") as logs:
            reservations.expire_due()
        self.assertIn("1 not collected in time", "\n".join(logs.output))

    def test_dashboard_users_tile_for_group_librarian(self):
        other = Group(name="Andere")
        bib, leser, anna = (User.query.filter_by(username=n).one() for n in ("bib", "leser", "anna"))
        db.session.add(other)
        bib.groups.append(self.group)
        leser.groups.append(self.group)
        anna.groups.append(other)
        db.session.commit()
        html = self.c.get("/").get_data(as_text=True)
        self.assertIn("Aktive Benutzer Ihrer Gruppen", html)
        tile = re.search(r"Aktive Benutzer Ihrer Gruppen</div><div class=\"value\">(\d+)<", html)
        self.assertEqual(tile.group(1), "2")         # bib and leser, not anna
        bib.groups.clear()
        bib.group_bound = False
        db.session.commit()
        html = self.c.get("/").get_data(as_text=True)
        tile = re.search(r"Aktive Benutzer</div><div class=\"value\">(\d+)<", html)
        self.assertEqual(tile.group(1), str(User.query.filter_by(active=True).count()))


if __name__ == "__main__":
    unittest.main()

"""Usability 3.6: tables as cards on phones, errors directly at the form field, undo at the circulation desk."""
import os
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CATALYTIX_DATA_DIR", tempfile.mkdtemp(prefix="catalytix-test-"))

from catalytix import create_app  # noqa: E402
from catalytix.models import Book, Group, Loan, Location, Reservation, User, db, set_setting  # noqa: E402

PW = "geheim12345"


class Base(unittest.TestCase):
    def setUp(self):
        self.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False, "SQLALCHEMY_DATABASE_URI": "sqlite://"})
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        from flask import g

        def _fresh():
            g.pop("_login_user", None)
            g.pop("_catalytix_locale", None)
        self.app.before_request_funcs.setdefault(None, []).insert(0, _fresh)
        self.group = Group(name="Klasse 7a")
        db.session.add(self.group)
        for name, role in (("admin", "admin"), ("bib", "librarian"), ("bib2", "librarian"), ("leser", "reader"),
                           ("anna", "reader")):
            u = User(username=name, display_name=name.title(), role=role, auth_source="local",
                     email=f"{name}@firma.local")
            u.set_password(PW)
            db.session.add(u)
        self.book = Book(title="Faust", authors="Goethe", signature="DE-1", copies=1)
        db.session.add(self.book)
        db.session.commit()
        self.c = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def login(self, name):
        self.c.post("/logout")
        self.c.post("/login", data={"username": name, "password": PW})

    def user(self, name):
        return User.query.filter_by(username=name).one()


# ---------------------------------------------------------------- 1. Tables as cards

class CardTableTests(Base):
    def test_loans_table_has_card_markup_with_translated_labels(self):
        db.session.add(Loan(book=self.book, user=self.user("leser"), due_at=date.today() + timedelta(days=5)))
        db.session.commit()
        self.login("bib")
        html = self.c.get("/ausleihen").get_data(as_text=True)
        self.assertIn('<table class="cards-sm">', html)
        self.assertIn('data-label="Benutzer"', html)
        self.assertIn('data-label="Ausgeliehen"', html)
        self.assertIn('class="actions-cell"', html)
        self.assertIn("Rückgabe", html)
        self.c.post("/sprache/en")
        html = self.c.get("/ausleihen").get_data(as_text=True)
        self.assertIn('data-label="Borrowed"', html)
        self.assertNotIn('data-label="Ausgeliehen"', html)

    def test_admin_tables_have_card_markup(self):
        self.login("admin")
        html = self.c.get("/admin/benutzer").get_data(as_text=True)
        self.assertIn('<table class="cards-sm">', html)
        self.assertIn('data-label="Rolle"', html)
        self.assertIn('data-label="Letzte Anmeldung"', html)
        from catalytix.models import MailLog
        db.session.add(MailLog(kind="test", to_addr="pc-0001@firma.local", subject="Test"))
        db.session.commit()
        html = self.c.get("/admin/email").get_data(as_text=True)
        self.assertIn('<table class="cards-sm">', html)
        self.assertIn('data-label="Empfänger"', html)

    def test_backup_table_has_card_markup(self):
        self.login("admin")
        r = self.c.get("/admin/datensicherung")
        html = r.get_data(as_text=True)
        if "nur für die eingebaute SQLite" not in html:      # only shown with the built-in SQLite database
            self.assertIn('<table class="cards-sm">', html)

    def test_catalog_list_has_card_markup(self):
        self.login("bib")
        html = self.c.get("/buecher").get_data(as_text=True)
        self.assertIn('<table class="cards-sm">', html)
        self.assertIn('data-label="Standort"', html)

    def test_css_only_on_phones(self):
        css = open(os.path.join(os.path.dirname(__file__), "..", "catalytix", "static", "css", "app.css"),
                   encoding="utf-8").read()
        block = css[css.index("table.cards-sm, table.cards-sm tbody"):]
        before = css[:css.index("table.cards-sm, table.cards-sm tbody")]
        self.assertTrue(before.rstrip().endswith("@media (max-width: 560px) {"))
        self.assertIn("content: attr(data-label)", block)


# ---------------------------------------------------------------- 2. Errors at the field

class FieldErrorTests(Base):
    def assertFieldError(self, html, field_id, name):
        m = re.search(r'<(input|select|textarea)[^>]*id="%s"[^>]*>' % field_id, html)
        self.assertIsNotNone(m, field_id)
        tag = m.group(0)
        self.assertIn('aria-invalid="true"', tag)
        self.assertIn(f'aria-describedby="err-{name}', tag)
        self.assertIn(f'class="field-error" id="err-{name}"', html)

    def test_user_new_keeps_input_and_marks_field(self):
        self.login("admin")
        r = self.c.post("/admin/benutzer/neu", data={"username": "neu", "display_name": "Neue Person",
                                                     "email": "kaputt", "role": "librarian", "password": "x" * 12,
                                                     "groups": [str(self.group.id)]})
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertFieldError(html, "f-email", "email")
        self.assertIn('value="Neue Person"', html)
        self.assertIn('value="kaputt"', html)
        self.assertRegex(html, r'<option value="librarian"\s+selected')
        self.assertRegex(html, r'name="groups" value="%d"\s+checked' % self.group.id)
        self.assertNotIn("x" * 12, html)                                    # passwords are never echoed
        self.assertIsNone(User.query.filter_by(username="neu").first())

    def test_user_edit_keeps_input_without_saving(self):
        self.login("admin")
        anna = self.user("anna")
        r = self.c.post(f"/admin/benutzer/{anna.id}", data={"username": "bib", "display_name": "Anna Neu",
                                                            "email": "anna.neu@firma.local", "role": "reader",
                                                            "active": "1"})
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertFieldError(html, "f-username", "username")
        self.assertIn("bereits vergeben", html)
        self.assertIn('value="Anna Neu"', html)
        self.assertIn('value="anna.neu@firma.local"', html)
        db.session.expire_all()
        anna = self.user("anna")
        self.assertEqual(anna.display_name, "Anna")                          # nothing saved
        self.assertEqual(anna.email, "anna@firma.local")

    def test_user_edit_unchecked_groups_stay_unchecked(self):
        self.login("admin")
        anna = self.user("anna")
        anna.groups = [self.group]
        db.session.commit()
        html = self.c.post(f"/admin/benutzer/{anna.id}", data={"username": "anna", "email": "kaputt",
                                                               "role": "reader", "active": "1"}).get_data(as_text=True)
        self.assertNotRegex(html, r'name="groups" value="%d"\s+checked' % self.group.id)
        db.session.expire_all()
        self.assertEqual([g.name for g in self.user("anna").groups], ["Klasse 7a"])

    def test_own_admin_role_error_at_role_field(self):
        self.login("admin")
        me = self.user("admin")
        html = self.c.post(f"/admin/benutzer/{me.id}", data={"username": "admin", "role": "reader",
                                                             "active": "1"}).get_data(as_text=True)
        self.assertFieldError(html, "f-role", "role")
        self.assertIn('aria-describedby="err-role h-role"', html)

    def test_group_forms(self):
        self.login("admin")
        db.session.add(Group(name="Physik"))
        db.session.commit()
        r = self.c.post("/admin/gruppen/neu", data={"name": "physik", "description": "Fachschaft",
                                                    "members": [str(self.user("anna").id)]})
        html = r.get_data(as_text=True)
        self.assertFieldError(html, "f-name", "name")
        self.assertIn('value="Fachschaft"', html)
        self.assertRegex(html, r'value="%d"\s+checked' % self.user("anna").id)
        r = self.c.post(f"/admin/gruppen/{self.group.id}", data={"name": "", "description": "Neu"})
        html = r.get_data(as_text=True)
        self.assertFieldError(html, "f-name", "name")
        self.assertIn('value="Neu"', html)
        db.session.expire_all()
        self.assertEqual(db.session.get(Group, self.group.id).name, "Klasse 7a")

    def test_location_rename_error_at_row(self):
        self.login("bib")
        a, b = Location(name="Regal A"), Location(name="Regal B")
        db.session.add_all([a, b])
        db.session.commit()
        r = self.c.post(f"/standorte/{a.id}/umbenennen", data={"name": "regal b", "note": "Notiz neu"})
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'id="err-loc-{a.id}-name"', html)
        self.assertIn('value="regal b"', html)
        self.assertIn('value="Notiz neu"', html)
        self.assertIn('value="Regal B"', html)                       # the other row shows its own value
        db.session.expire_all()
        self.assertEqual(db.session.get(Location, a.id).name, "Regal A")
        r = self.c.post("/standorte/neu", data={"names": "   "})
        self.assertFieldError(r.get_data(as_text=True), "f-names", "names")

    def test_book_edit_keeps_input_without_saving(self):
        self.login("bib")
        db.session.add(Location(name="Regal A"))
        db.session.commit()
        r = self.c.post(f"/buecher/{self.book.id}/bearbeiten", data={"title": "Faust (neu)", "authors": "J. W. Goethe",
                                                                     "location": "Keller", "copies": "3"})
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertFieldError(html, "f-location", "location")
        self.assertIn('value="Faust (neu)"', html)
        self.assertIn('value="J. W. Goethe"', html)
        self.assertIn('value="3"', html)
        db.session.expire_all()
        book = db.session.get(Book, self.book.id)
        self.assertEqual((book.title, book.authors, book.copies), ("Faust", "Goethe", 1))

    def test_book_new_title_missing(self):
        self.login("bib")
        r = self.c.post("/buecher/neu", data={"title": " ", "authors": "Schiller", "isbn": "9783161484100"})
        html = r.get_data(as_text=True)
        self.assertFieldError(html, "f-title", "title")
        self.assertIn('value="Schiller"', html)
        self.assertEqual(Book.query.count(), 1)

    def test_profile_data_and_password(self):
        self.login("leser")
        r = self.c.post("/profil", data={"action": "data", "display_name": "Lena Leser", "email": "anna@firma.local"})
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertFieldError(html, "f-email", "email")
        self.assertIn('value="Lena Leser"', html)
        db.session.expire_all()
        self.assertEqual(self.user("leser").display_name, "Leser")
        r = self.c.post("/profil", data={"current": PW, "new": "neuesPasswort1", "new2": "anders12345"})
        html = r.get_data(as_text=True)
        self.assertFieldError(html, "f-new2", "new2")
        self.assertNotIn("neuesPasswort1", html)
        r = self.c.post("/profil", data={"current": "falsch", "new": "neuesPasswort1", "new2": "neuesPasswort1"})
        self.assertFieldError(r.get_data(as_text=True), "f-current", "current")
        # the other form on the page is not filled with the posted values
        self.assertIn('value="Leser"', r.get_data(as_text=True))

    def test_profile_success_still_redirects(self):
        self.login("leser")
        r = self.c.post("/profil", data={"action": "data", "display_name": "Lena", "email": "lena@firma.local"})
        self.assertEqual(r.status_code, 302)

    def test_english_error_at_field(self):
        self.login("leser")
        self.c.post("/sprache/en")
        html = self.c.post("/profil", data={"action": "data", "display_name": "",
                                            "email": ""}).get_data(as_text=True)
        self.assertFieldError(html, "f-display-name", "display_name")
        self.assertIn("Please enter a name.", html)


# ---------------------------------------------------------------- 3. Undo at the desk

class DeskUndoTests(Base):
    def setUp(self):
        super().setUp()
        self.mail = mock.patch("catalytix.mailer.notify_reservation_ready").start()
        self.addCleanup(mock.patch.stopall)
        self.login("bib")

    def lend(self, user="leser"):
        return self.c.post("/theke", data={"modus": "ausleihe", "benutzer": user, "book_id": self.book.id},
                           follow_redirects=True).get_data(as_text=True)

    def give_back(self):
        return self.c.post("/theke", data={"modus": "rueckgabe", "code": "DE-1", "auto": "1"},
                           follow_redirects=True).get_data(as_text=True)

    def undo(self, kind, loan_id, follow=True):
        return self.c.post("/theke/rueckgaengig", data={"art": kind, "loan_id": loan_id, "modus": kind},
                           follow_redirects=follow)

    def test_lend_offers_undo_and_undo_deletes_loan(self):
        html = self.lend()
        loan = Loan.query.one()
        self.assertIn("data-desk-undo", html)
        self.assertIn("/theke/rueckgaengig", html)
        self.assertIn(f'name="loan_id" value="{loan.id}"', html)
        self.assertIn("verliehen", html)
        html = self.undo("ausleihe", loan.id).get_data(as_text=True)
        self.assertIn("rückgängig gemacht", html)
        self.assertEqual(Loan.query.count(), 0)
        self.assertNotIn("data-desk-undo", html)

    def test_undo_needs_post(self):
        self.lend()
        self.assertEqual(self.c.get("/theke/rueckgaengig").status_code, 405)
        self.assertEqual(self.c.post("/theke/rueckgaengig", data={"art": "x", "loan_id": 1}).status_code, 400)

    def test_return_undo_reopens_with_old_due_date(self):
        self.lend()
        loan = Loan.query.one()
        due = date.today() + timedelta(days=21)
        loan.due_at = due
        db.session.commit()
        html = self.give_back()
        self.assertIn("zurückgenommen", html)
        self.assertIn("data-desk-undo", html)
        self.assertIsNotNone(db.session.get(Loan, loan.id).returned_at)
        html = self.undo("rueckgabe", loan.id).get_data(as_text=True)
        self.assertIn("Rückgabe von „Faust“ rückgängig gemacht", html)
        db.session.expire_all()
        loan = db.session.get(Loan, loan.id)
        self.assertIsNone(loan.returned_at)
        self.assertIsNone(loan.returned_by_id)
        self.assertEqual(loan.due_at, due)

    def test_undo_by_other_librarian_refused(self):
        self.lend()
        loan = Loan.query.one()
        self.login("bib2")
        self.assertNotIn("data-desk-undo", self.c.get("/theke").get_data(as_text=True))
        html = self.undo("ausleihe", loan.id).get_data(as_text=True)
        self.assertIn("nur, wer die Ausleihe erfasst hat", html)
        self.assertEqual(Loan.query.count(), 1)
        self.login("bib")
        self.give_back()
        self.login("bib2")
        html = self.undo("rueckgabe", loan.id).get_data(as_text=True)
        self.assertIn("nur, wer die Rückgabe erfasst hat", html)
        self.assertIsNotNone(db.session.get(Loan, loan.id).returned_at)

    def test_reader_cannot_undo(self):
        self.lend()
        loan = Loan.query.one()
        self.login("leser")
        self.assertEqual(self.undo("ausleihe", loan.id, follow=False).status_code, 403)

    def test_after_ten_minutes_refused(self):
        self.lend()
        loan = Loan.query.one()
        loan.loaned_at = datetime.now() - timedelta(minutes=11)
        db.session.commit()
        self.assertNotIn("data-desk-undo", self.c.get("/theke").get_data(as_text=True))
        html = self.undo("ausleihe", loan.id).get_data(as_text=True)
        self.assertIn("nur innerhalb von 10 Minuten", html)
        self.assertEqual(Loan.query.count(), 1)
        self.give_back()
        loan = db.session.get(Loan, loan.id)
        loan.returned_at = datetime.now() - timedelta(minutes=11)
        db.session.commit()
        html = self.undo("rueckgabe", loan.id).get_data(as_text=True)
        self.assertIn("nur innerhalb von 10 Minuten", html)
        self.assertIsNotNone(db.session.get(Loan, loan.id).returned_at)

    def test_lend_undo_refused_after_renewal_or_return(self):
        self.lend()
        loan = Loan.query.one()
        self.c.post(f"/ausleihen/{loan.id}/verlaengern")
        html = self.undo("ausleihe", loan.id).get_data(as_text=True)
        self.assertIn("inzwischen verlängert", html)
        self.assertEqual(Loan.query.count(), 1)
        self.give_back()
        html = self.undo("ausleihe", loan.id).get_data(as_text=True)
        self.assertIn("inzwischen zurückgenommen", html)

    def test_return_undo_refused_when_lent_again(self):
        self.lend()
        loan = Loan.query.one()
        self.give_back()
        self.lend("anna")
        html = self.undo("rueckgabe", loan.id).get_data(as_text=True)
        self.assertIn("inzwischen wieder verliehen", html)
        self.assertIsNotNone(db.session.get(Loan, loan.id).returned_at)

    def test_return_undo_refused_when_held_for_reservation(self):
        set_setting("reservations_enabled", "1")
        db.session.commit()
        self.lend()
        loan = Loan.query.one()
        db.session.add(Reservation(book_id=self.book.id, user_id=self.user("anna").id))
        db.session.commit()
        html = self.give_back()
        self.assertNotIn("data-desk-undo", html)                     # copy is held: no undo offered
        self.assertEqual(Reservation.query.one().status, "ready")
        html = self.undo("rueckgabe", loan.id).get_data(as_text=True)
        self.assertIn("für eine Vormerkung zurückgelegt", html)
        self.assertIsNotNone(db.session.get(Loan, loan.id).returned_at)

    def test_lend_undo_restores_ready_reservation_exactly(self):
        set_setting("reservations_enabled", "1")
        db.session.commit()
        until = date.today() + timedelta(days=4)
        ready_at = datetime.now() - timedelta(days=1)
        res = Reservation(book_id=self.book.id, user_id=self.user("leser").id, status="ready",
                          ready_at=ready_at, hold_until=until, created_at=datetime.now() - timedelta(days=3))
        db.session.add(res)
        db.session.commit()
        self.lend()
        self.assertEqual(db.session.get(Reservation, res.id).status, "done")
        loan = Loan.query.one()
        html = self.undo("ausleihe", loan.id).get_data(as_text=True)
        self.assertIn("Die Vormerkung gilt wieder", html)
        db.session.expire_all()
        res = db.session.get(Reservation, res.id)
        self.assertEqual((res.status, res.hold_until, res.ready_at, res.closed_at), ("ready", until, ready_at, None))
        self.assertEqual(Loan.query.count(), 0)
        self.mail.assert_not_called()                                # still held: no new "ready" mail

    def test_lend_undo_restores_waiting_reservation(self):
        set_setting("reservations_enabled", "1")
        self.book.copies = 2
        other = Loan(book=self.book, user=self.user("anna"), due_at=date.today() + timedelta(days=3))
        db.session.add(other)
        res = Reservation(book_id=self.book.id, user_id=self.user("leser").id, status="waiting",
                          created_at=datetime.now() - timedelta(days=2))
        db.session.add(res)
        db.session.commit()
        self.lend()
        self.assertEqual(db.session.get(Reservation, res.id).status, "done")
        loan = Loan.query.filter_by(user_id=self.user("leser").id).one()
        self.undo("ausleihe", loan.id)
        db.session.expire_all()
        res = db.session.get(Reservation, res.id)
        self.assertIn(res.status, ("waiting", "ready"))           # back in the queue (and the free copy is its turn)
        self.assertIsNone(res.closed_at)

    def test_undo_twice_is_harmless(self):
        self.lend()
        loan_id = Loan.query.one().id
        self.undo("ausleihe", loan_id)
        html = self.undo("ausleihe", loan_id).get_data(as_text=True)
        self.assertIn("gibt es nicht mehr", html)

    def test_auto_return_default_on(self):
        html = self.c.get("/theke?modus=rueckgabe").get_data(as_text=True)
        self.assertRegex(html, r'name="auto" value="1"\s+checked')

    def test_help_mentions_undo_and_mail(self):
        de = self.c.get("/hilfe?thema=desk").get_data(as_text=True)
        self.assertIn("Rückgängig", de)
        self.assertIn("nicht zurückgeholt", de)
        self.c.post("/sprache/en")
        en = self.c.get("/hilfe?thema=desk").get_data(as_text=True)
        self.assertIn("Undo", en)


if __name__ == "__main__":
    unittest.main()

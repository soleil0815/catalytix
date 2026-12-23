"""Screenshots for the manuals (docs/manual/img/ German, docs/manual/img/en/ English).

    python3 tools/manual_shots.py de                 # all German screenshots -> docs/manual/img/
    python3 tools/manual_shots.py en                 # all English screenshots -> docs/manual/img/en/
    python3 tools/manual_shots.py de 08 19 33        # only these (file name prefixes)
    python3 tools/manual_shots.py de --out /tmp/x    # somewhere else (for a look first)

Starts a throw-away instance (own data folder, no scheduler, no outgoing connections) with neutral demo data:
invented books, authors and people, addresses under firma.local, the network 10.0.10.0/24. Never use real
book titles, names or domains here. Needs Playwright with Chromium (pre-installed in the Claude sessions).

Desktop pages: 1280 × 800 CSS pixels at scale 1.5 (1920 × 1200); single boxes cut out of such a page at scale 2;
phone: 390 × 760 at scale 2. Dates are relative to today, so the pictures always look current.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DATA = ""
PW = "Beispiel-Kennwort-1"          # demo accounts only, never a real password
DESK = {"width": 1280, "height": 800}     # at scale 1.5 -> 1920 × 1200
PHONE = {"width": 390, "height": 760}

# ------------------------------------------------------------------ demo data (German / English)
TEXT: dict[str, dict[str, Any]] = {
    "de": {
        "library": "Bibliothek des Ausbildungsinstituts",
        "people": {"anna": "Anna Admin", "ben": "Ben Verwalter", "jan": "Jan Muster", "lea": "Lea Leser",
                   "nina": "Nina Neu", "tom": "Tom Beispiel"},
        "groups": [("IT-Ausbildung", "Fachinformatik, Systemintegration", "#2f6f62", True),
                   ("Büromanagement", "Auszubildende im Büromanagement", "#8a5a2b", True),
                   ("Präsenzbestand", "Nur vor Ort", "#6b3a8a", False)],
        "locations": ["Lesesaal", "Regal A1", "Regal A2", "Regal B1", "Regal B2", "Schulungsschrank"],
        "typo_location": "Regl A1",
        "lang": "Deutsch",
        "editorial": "Redaktionsteam",
        "device": "iPhone",
    },
    "en": {
        "library": "Training Centre Library",
        "people": {"anna": "Anna Admin", "ben": "Ben Librarian", "jan": "Jan Miller", "lea": "Lea Reader",
                   "nina": "Nina New", "tom": "Tom Example"},
        "groups": [("IT Training", "IT specialists, systems integration", "#2f6f62", True),
                   ("Office Management", "Apprentices in office management", "#8a5a2b", True),
                   ("Reference Only", "On site only", "#6b3a8a", False)],
        "locations": ["Reading room", "Shelf A1", "Shelf A2", "Shelf B1", "Shelf B2", "Training cupboard"],
        "typo_location": "Shelv A1",
        "lang": "English",
        "editorial": "Editorial team",
        "device": "iPhone",
    },
}

# key, (de title, de subtitle, de category), (en ...), authors, publisher, year, pages, copies, group index, location
# index, signature, days ago added
BOOKS: list[tuple[Any, ...]] = [
    ("bewerbung", ("Bewerbung und Beruf", "", "Beruf"), ("Applications and Careers", "", "Careers"),
     "Maria Muster|Mary Sample", "Lindenhof Verlag|Lindenhof Press", 2023, 240, 2, None, 3, "BER-001", 1),
    ("etechnik", ("Elektrotechnik für Auszubildende", "", "Technik"),
     ("Electrical Engineering for Apprentices", "", "Engineering"),
     "Peter Beispiel|Peter Example", "Feldweg Verlag|Fieldway Books", 2022, 512, 1, None, 4, "TEC-001", 2),
    ("sql", ("SQL – Grundlagen für Ausbildung und Praxis", "", "Datenbanken"),
     ("SQL – The Basics for Training and Practice", "", "Databases"),
     "Ralf Adams|Ralph Adams", "Brückenverlag|Bridgeway", 2021, 380, 2, None, 2, "INF-004", 3),
    ("projekt", ("Projektmanagement kompakt", "", "Management"), ("Project Management in Brief", "", "Management"),
     "Sabine Muster|Sarah Sample", "Lindenhof Verlag|Lindenhof Press", 2020, 220, 2, None, 3, "MAN-001", 4),
    ("python", ("Python für Einsteiger", "", "Programmierung"), ("Python for Starters", "", "Programming"),
     "Erik Lindqvist", "Nordlicht Verlag|Northlight Books", 2024, 460, 2, None, 1, "INF-005", 5),
    ("lesbar", ("Lesbarer Code", "Refactoring, Muster, Tests und Techniken für sauberen Code", "Programmierung"),
     ("Readable Code", "Refactoring, patterns, testing and techniques for clean software", "Programming"),
     "Robert Klarmann|Robert Clarke", "Hellwerk|Brightwire", 2019, 480, 1, None, 1, "INF-001", 8),
    ("handbuch", ("Das Handbuch für IT-Fachkräfte", "Der Begleiter für Ihre Ausbildung", "Ausbildung"),
     ("The IT Specialist's Handbook", "A companion for your apprenticeship", "Training"),
     "Simon Kessler", "Nordfeld Verlag|Northfield Press", 2021, 1290, 3, 0, 2, "INF-002", 9),
    ("netze", ("Computernetze", "", "Netzwerke"), ("Computer Networks", "", "Networking"),
     "Jakob Kern, Katrin Rohde|James Kern, Kate Rowe", "Brückenverlag|Bridgeway", 2022, 850, 2, 0, 4, "INF-003", 10),
    ("linux", ("Linux-Befehlsreferenz", "", "Betriebssysteme"), ("Linux Command Reference", "", "Operating systems"),
     "Michael Keller|Michael Kellner", "Nordlicht Verlag|Northlight Books", 2023, 320, 2, 0, 5, "INF-006", 11),
    ("pruefung", ("Prüfungstrainer Büromanagement", "", "Prüfung"),
     ("Exam Trainer for Office Management", "", "Exams"),
     "Lisa Beispiel|Lisa Example", "Feldweg Verlag|Fieldway Books", 2024, 300, 1, 1, 5, "BUE-001", 12),
    ("englisch", ("Business-Englisch im Beruf", "", "Sprachen"), ("Business English at Work", "", "Languages"),
     "Helen Brooks", "Westtor Verlag|Westgate Books", 2022, 260, 1, 1, 5, "BUE-002", 13),
    ("woerterbuch", ("Wörterbuch für Rechtschreibung und Stil", "", "Nachschlagewerk"),
     ("Spelling and Style Dictionary", "", "Reference"),
     "", "Westtor Nachschlagewerke|Westgate Reference", 2024, 1300, 1, 2, 0, "REF-001", 14),
]


def isbn13(n: int) -> str:
    """A valid (invented) ISBN-13 in the German range 978-3-91…"""
    body = f"978391{n:06d}"
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(body))
    return body + str((10 - total % 10) % 10)


def pick(value: str, lang: str) -> str:
    """'German|English' or one value for both."""
    parts = value.split("|")
    return parts[1] if lang == "en" and len(parts) > 1 else parts[0]


def seed(lang: str) -> None:
    from catalytix import twofa
    from catalytix.models import (Book, Group, Loan, Location, Reservation, User, db, set_setting)
    t = TEXT[lang]
    now = datetime.now().replace(microsecond=0)
    today = date.today()

    for key, value in {
        "setup_completed": "1", "library_name": t["library"], "default_language": lang,
        "loan_days": "28", "extension_days": "14", "max_extensions": "2", "max_loans": "0",
        "reservations_enabled": "1", "reservation_hold_days": "7", "reservation_max": "5",
        "mfa_policy": "none", "mfa_internal": "same", "internal_networks": "10.0.10.0/24",
        "registration_mode": "approval", "registration_verify_email": "1", "registration_notify_admins": "1",
        "session_hours": "12", "session_admin_minutes": "60", "session_warning": "1",
        "retention_months": "12", "backup_enabled": "1", "backup_keep": "10", "backup_hour": "2",
        "update_check": "1",
        "app_base_url": "https://bibliothek.firma.local" if lang == "de" else "https://library.firma.local",
        "mail_enabled": "1", "smtp_host": "mail.firma.local", "smtp_port": "587", "smtp_security": "starttls",
        "smtp_user": "bibliothek@firma.local" if lang == "de" else "library@firma.local",
        "smtp_from": "bibliothek@firma.local" if lang == "de" else "library@firma.local",
        "smtp_from_name": t["library"], "notify_loan": "1", "reminder_on": "1", "reminder_days": "2",
        "overdue_on": "1", "overdue_repeat_days": "7", "overdue_max": "3",
        "ldap_enabled": "1", "ldap_server": "ldaps://dc1.firma.local", "ldap_security": "ldaps",
        "ldap_base_dn": "DC=firma,DC=local",
        "ldap_bind_dn": "CN=svc-catalytix,OU=Dienstkonten,DC=firma,DC=local" if lang == "de"
        else "CN=svc-catalytix,OU=Service accounts,DC=firma,DC=local",
        "ldap_upn_suffix": "firma.local", "ldap_admin_rules": "Bibliothek-Admins" if lang == "de" else "Library-Admins",
        "ldap_librarian_rules": "Bibliothek-Personal" if lang == "de" else "Library-Staff",
        "ldap_login_rules": "Bibliothek-Leser\nAuszubildende" if lang == "de" else "Library-Readers\nApprentices",
    }.items():
        set_setting(key, value)

    record = {      # record of processing activities (screenshot 44)
        "de": {"vvt_controller_name": "Ausbildungsinstitut Beispiel", "vvt_controller_address":
               "Musterweg 1\n12345 Musterstadt", "vvt_controller_head": "Maria Muster (Leitung)",
               "vvt_contact": "Ben Verwalter", "vvt_dept": "Bibliothek", "vvt_dpo_name": "Dana Beispiel",
               "vvt_controller_email": "info@firma.local", "vvt_dpo_email": "datenschutz@firma.local"},
        "en": {"vvt_controller_name": "Example Training Centre", "vvt_controller_address":
               "1 Sample Street\n12345 Sampletown", "vvt_controller_head": "Mary Sample (Director)",
               "vvt_contact": "Ben Librarian", "vvt_dept": "Library", "vvt_dpo_name": "Dana Example",
               "vvt_controller_email": "info@firma.local", "vvt_dpo_email": "privacy@firma.local"}}[lang]
    for key, value in {**record, "vvt_operation": "own", "vvt_legal_basis": "contract",
                       "vvt_updated": now.isoformat()}.items():
        set_setting(key, value)

    groups = []
    for name, desc, color, lendable in t["groups"]:
        g = Group(name=name, description=desc, color=color, lendable=lendable)
        db.session.add(g)
        groups.append(g)
    for name in t["locations"]:
        db.session.add(Location(name=name))

    people = {}
    roles = {"anna": "admin", "ben": "librarian"}
    seen = {"anna": 0, "ben": 0, "jan": 1, "lea": 0, "tom": 2}
    for key, display in t["people"].items():
        u = User(username=key, display_name=display, email=f"{key}@firma.local", role=roles.get(key, "reader"),
                 auth_source="local", language=lang)
        u.set_password(PW)
        if key in seen:
            u.last_login = now - timedelta(days=seen[key], hours=2)
        if key == "nina":
            u.self_registered, u.pending_approval, u.email_verified = True, True, True
        db.session.add(u)
        people[key] = u
    people["jan"].groups = [groups[0]]
    people["lea"].groups = [groups[0]]
    people["tom"].groups = [groups[1]]
    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    people["tom"].totp_secret = twofa.encrypt(secret)
    people["tom"].totp_enabled = True

    books = {}
    for n, (key, de, en, authors, publisher, year, pages, copies, gi, li, sig, ago) in enumerate(BOOKS, 1):
        title, subtitle, category = de if lang == "de" else en
        if key == "woerterbuch":
            authors = t["editorial"]
        b = Book(isbn=isbn13(n * 1111), title=title, subtitle=subtitle, authors=pick(authors, lang),
                 publisher=pick(publisher, lang), published=str(year), pages=pages, language=t["lang"],
                 category=category, location=t["locations"][li], signature=sig, copies=copies,
                 group=groups[gi] if gi is not None else None, created_at=now - timedelta(days=ago))
        db.session.add(b)
        books[key] = b
    books["englisch"].location = t["typo_location"]          # freely typed, with a typo (screenshot 16)
    db.session.flush()

    def loan(book: str, who: str, ago: int, due_in: int, returned: int | None = None) -> None:
        lo = Loan(book=books[book], user=people[who], issued_by=people["ben"],
                  loaned_at=now - timedelta(days=ago, hours=3), due_at=today + timedelta(days=due_in))
        if returned is not None:
            lo.returned_at = now - timedelta(days=returned)
            lo.returned_by = people["ben"]
        db.session.add(lo)

    loan("bewerbung", "ben", 3, 25)
    loan("pruefung", "tom", 40, -12)
    loan("sql", "jan", 33, -5)
    loan("projekt", "lea", 26, 2)
    loan("netze", "lea", 9, 19)
    loan("lesbar", "tom", 19, 9)
    loan("linux", "jan", 5, 23)
    loan("python", "lea", 62, -34, returned=36)
    loan("handbuch", "lea", 90, -62, returned=70)
    db.session.add(Reservation(book=books["lesbar"], user=people["lea"], created_at=now - timedelta(days=3)))
    db.session.add(Reservation(book=books["lesbar"], user=people["jan"], created_at=now - timedelta(days=2)))

    # update check: a newer patch release, published two days ago (screenshots 42 and 43)
    from catalytix import __version__
    major, minor, patch = (int(x) for x in __version__.split("."))
    set_setting("update_check_result", json.dumps({
        "checked": (now - timedelta(hours=3)).isoformat(timespec="seconds"), "ok": True,
        "latest": f"{major}.{minor}.{patch + 1}",
        "published": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds"),
        "url": "https://github.com/soleil0815/catalytix/releases"}))
    db.session.commit()


# ------------------------------------------------------------------ server
def start(lang: str) -> tuple[Any, Any, str]:
    # the backup page shows the folder: use /data like in the container when it is free (removed afterwards)
    global DATA
    DATA = "/data" if not os.path.exists("/data") and os.access("/", os.W_OK) else tempfile.mkdtemp(prefix="catalytix-shots-")
    data = DATA
    os.makedirs(data, exist_ok=True)
    os.environ.update(CATALYTIX_DATA_DIR=data, CATALYTIX_SCHEDULER="0", CATALYTIX_SECRET_KEY=secrets.token_hex(32),
                      CATALYTIX_LOGLEVEL="WARNING")
    import logging

    from werkzeug.serving import make_server

    import requests

    def offline(*_a: Any, **_k: Any) -> NoReturn:
        raise requests.ConnectionError("no outgoing connections while taking manual screenshots")
    setattr(requests.sessions.Session, "request", offline)         # ISBN services, covers, update check: never asked

    from catalytix import create_app
    app = create_app()
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    app.config["WTF_CSRF_ENABLED"] = True
    with app.app_context():
        seed(lang)
        from catalytix import backup
        if backup.supported():
            for days, kind in ((1, ""), (0, "-manuell")):
                backup.create_backup(kind, now=datetime.now() - timedelta(days=days, hours=1))
    server = make_server("localhost", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return app, server, f"http://localhost:{server.server_port}"


# ------------------------------------------------------------------ taking pictures
class Shooter:
    def __init__(self, browser: Any, base: str, lang: str, out: Path) -> None:
        self.browser, self.base, self.lang, self.out = browser, base, lang, out
        self.locale = "de-DE" if lang == "de" else "en-GB"
        self.pages: dict[tuple[str, bool, bool], Any] = {}

    def page(self, who: str | None, phone: bool = False, card: bool = False) -> Any:
        """Pages at 1.5× (whole pages) or 2× (phone, single cards)."""
        key = (who or "-", phone, card)
        if key not in self.pages:
            ctx = self.browser.new_context(viewport=PHONE if phone else DESK,
                                           device_scale_factor=2 if phone or card else 1.5,
                                           locale=self.locale, timezone_id="Europe/Berlin",
                                           extra_http_headers={"Accept-Language": self.locale})
            ctx.set_default_timeout(8000)
            page = ctx.new_page()
            if who:
                self.sign_in(page, who)
            self.pages[key] = page
        return self.pages[key]

    def sign_in(self, page: Any, who: str) -> None:
        page.goto(self.base + "/login")
        page.fill("#username", who)
        page.fill("#password", PW)
        page.click("form:has(#password) button.primary")
        page.wait_for_load_state("load")
        if "/login/2fa" in page.url:
            from catalytix.twofa import totp_now
            page.fill("#code", totp_now("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"))
            page.click("form:has(#code) button.primary")
            page.wait_for_load_state("load")

    def go(self, page: Any, path: str) -> None:
        page.goto(self.base + path)
        page.wait_for_load_state("load")
        page.evaluate("document.fonts.ready")
        page.wait_for_timeout(250)

    def save(self, page: Any, name: str, full: bool = False) -> None:
        page.mouse.move(0, 0)
        page.screenshot(path=str(self.out / name), type="jpeg", quality=86, full_page=full)

    def box(self, page: Any, selector: str, name: str, closest: str = ".card, dialog, .notice, section") -> None:
        """Cut out one box (the closest card around the selector); the top bar must not cover it."""
        page.add_style_tag(content=".topbar { position: static !important }")
        handle = page.locator(selector).first.evaluate_handle(f"e => e.closest({closest!r}) || e")
        page.mouse.move(0, 0)
        handle.as_element().screenshot(path=str(self.out / name), type="jpeg", quality=86)


def shots(s: Shooter) -> dict[str, Callable[[], None]]:
    de = s.lang == "de"

    def p01() -> None:
        p = s.page("ben"); s.go(p, "/"); s.save(p, "01-uebersicht-verwalter.jpg")

    def p02() -> None:
        p = s.page("ben"); s.go(p, "/hilfe?thema=desk")
        s.save(p, "02-hilfe.jpg")

    def p03() -> None:
        p = s.page("lea"); s.go(p, "/neuigkeiten"); s.save(p, "03-neuigkeiten.jpg")

    def p04() -> None:
        p = s.page(None); s.go(p, "/login"); p.focus("#username"); s.save(p, "04-anmeldung.jpg")

    def p05() -> None:
        p = s.page(None)
        p.context.clear_cookies()
        s.go(p, "/login")
        p.fill("#username", "tom"); p.fill("#password", PW); p.click("form:has(#password) button.primary")
        p.wait_for_load_state("load")
        p.fill("#code", "123456"); p.evaluate("document.activeElement.blur()")
        s.save(p, "05-zweiter-faktor.jpg")
        p.context.clear_cookies()

    def p06() -> None:
        p = s.page(None, phone=True); s.go(p, "/login"); p.focus("#username"); s.save(p, "06a-handy-anmeldung.jpg")
        p = s.page("lea", phone=True); s.go(p, "/"); s.save(p, "06b-handy-uebersicht.jpg")
        p.locator("[data-nav-toggle], .nav-toggle, button[aria-controls]").first.click()
        p.wait_for_timeout(400); s.save(p, "06c-handy-menue.jpg")

    def p07() -> None:
        p = s.page("lea"); s.go(p, "/"); s.save(p, "07-uebersicht-leser.jpg")

    def p08() -> None:
        p = s.page("lea"); s.go(p, "/buecher"); s.save(p, "08-katalog.jpg")

    def book_id(key: str) -> int:
        idx = [b[0] for b in BOOKS].index(key) + 1
        return idx

    def p09() -> None:
        p = s.page("lea"); s.go(p, f"/buecher/{book_id('handbuch')}"); s.save(p, "09-buchseite.jpg")

    def p10() -> None:
        p = s.page("lea"); s.go(p, f"/buecher/{book_id('lesbar')}"); s.save(p, "10-vorgemerkt.jpg")

    def p11() -> None:
        p = s.page("lea"); s.go(p, "/ausleihen"); s.save(p, "11-meine-ausleihen.jpg")

    def p12() -> None:
        p = s.page("lea"); s.go(p, "/profil"); s.save(p, "12-profil.jpg")

    def p13() -> None:
        p = s.page("jan", card=True); s.go(p, "/profil/sicherheit")
        p.locator("form[action$='/app/einrichten'] button").first.click()
        p.wait_for_load_state("load")
        s.box(p, "#f-code", "13-authenticator.jpg")

    def p14() -> None:
        p = s.page("ben"); s.go(p, "/buecher/neu")
        p.fill("#f-isbn" if p.locator("#f-isbn").count() else "input[name=isbn]", isbn13(9999))
        for sel, val in (("input[name=title]", "Netzwerklabore für Einsteiger" if de else "Networking Labs for Beginners"),
                         ("input[name=authors]", "Michael Keller" if de else "Michael Kellner"),
                         ("input[name=publisher]", "Hafenbuch Verlag" if de else "Harbour Books"),
                         ("input[name=published]", "2025"), ("input[name=pages]", "410"),
                         ("input[name=language]", TEXT[s.lang]["lang"]),
                         ("input[name=category]", "Netzwerke" if de else "Networks")):
            if p.locator(sel).count():
                p.fill(sel, val)
        s.save(p, "14-buch-erfassen.jpg", full=True)

    def p15() -> None:
        p = s.page("ben"); s.go(p, "/buecher/schnellerfassung")
        inp = p.locator("input.isbn-input, input[name=isbn]").first
        inp.fill(BOOKS_ISBN["lesbar"]); inp.press("Enter")
        p.wait_for_timeout(1200)
        s.save(p, "15-schnellerfassung.jpg")

    def p16() -> None:
        p = s.page("ben"); s.go(p, "/standorte"); s.save(p, "16-standorte.jpg", full=True)

    def p17() -> None:
        p = s.page("ben"); s.go(p, "/buecher"); s.save(p, "17-katalog-verleihen.jpg")

    def p18() -> None:
        p = s.page("ben", card=True); s.go(p, f"/buecher/{book_id('englisch')}")
        s.box(p, "#verleihen", "18-verleihen-formular.jpg")

    def p19() -> None:
        p = s.page("ben"); s.go(p, "/theke")
        u = p.locator("[data-user-search], input[name=benutzer]").first
        u.fill("lea"); p.wait_for_timeout(800)
        p.keyboard.press("ArrowDown"); p.keyboard.press("Enter"); p.wait_for_timeout(800)
        s.save(p, "19-theke.jpg")

    def p20() -> None:
        p = s.page("ben"); s.go(p, "/theke?modus=rueckgabe")
        p.fill("#return-code", "Computernetze" if de else "Computer Networks"); p.press("#return-code", "Enter")
        p.wait_for_load_state("load"); p.wait_for_timeout(600)
        s.save(p, "20-rueckgabe.jpg")

    def p21() -> None:
        p = s.page("ben", card=True); s.go(p, f"/buecher/{book_id('lesbar')}")
        s.box(p, "h3:has-text('Vormerkungen')" if de else "h3:has-text('Reservations')", "21-warteschlange.jpg")

    def p22() -> None:
        p = s.page("ben"); s.go(p, "/ausleihen?alle=1"); s.save(p, "22-alle-ausleihen.jpg")

    def p23() -> None:
        p = s.page("anna"); s.go(p, "/admin/benutzer"); s.save(p, "23-benutzer.jpg")

    def user_id(key: str) -> int:
        return list(TEXT[s.lang]["people"]).index(key) + 1

    def p24() -> None:
        p = s.page("anna"); s.go(p, f"/admin/benutzer/{user_id('lea')}"); s.save(p, "24-konto-bearbeiten.jpg")

    def p25() -> None:
        p = s.page("anna", card=True); s.go(p, f"/admin/benutzer/{user_id('tom')}")
        s.box(p, "form[action$='2fa-zuruecksetzen']", "25-anmeldung-sicherheit.jpg")

    def p26() -> None:
        p = s.page("anna"); s.go(p, "/admin/gruppen"); s.save(p, "26-gruppen.jpg")

    def p27() -> None:
        p = s.page("anna"); s.go(p, "/admin/gruppen/3"); s.save(p, "27-gruppe-praesenz.jpg")

    def p28() -> None:
        p = s.page("anna"); s.go(p, f"/buecher/{book_id('woerterbuch')}"); s.save(p, "28-buch-praesenz.jpg")

    def p29() -> None:
        p = s.page("anna"); s.go(p, "/admin/verzeichnisdienst"); s.save(p, "29-ad-verbindung.jpg")

    def p30() -> None:
        p = s.page("anna", card=True); s.go(p, "/admin/verzeichnisdienst")
        s.box(p, "textarea[name=ldap_admin_rules]", "30-ad-rollen.jpg")

    def p31() -> None:
        p = s.page("anna"); s.go(p, "/admin/email"); s.save(p, "31-email.jpg")

    def p32() -> None:
        p = s.page("anna"); s.go(p, "/admin/erscheinungsbild"); s.save(p, "32-erscheinungsbild.jpg")

    def p33() -> None:
        p = s.page("anna"); s.go(p, "/admin/einstellungen?bereich=ausleihe"); s.save(p, "33-einstellungen.jpg")

    def p34() -> None:
        p = s.page("anna", card=True); s.go(p, "/admin/einstellungen?bereich=konten")
        s.box(p, "#registrierung", "34-selbstregistrierung.jpg")

    def p35() -> None:
        p = s.page("anna", card=True); s.go(p, "/admin/einstellungen?bereich=sicherheit")
        s.box(p, "#zwei-faktor", "35-zwei-faktor.jpg")

    def p36() -> None:
        p = s.page("anna", card=True); s.go(p, "/admin/einstellungen?bereich=datenschutz")
        s.box(p, "#aufbewahrung", "36-aufbewahrung.jpg")

    def p37() -> None:
        p = s.page("anna"); s.go(p, "/admin/datensicherung"); s.save(p, "37-datensicherung.jpg")

    def p38() -> None:
        p = s.page("anna", card=True); s.go(p, "/admin/einstellungen?bereich=sicherheit")
        s.box(p, "#abmeldung", "38-automatische-abmeldung.jpg")

    def p39() -> None:
        p = s.page("lea", card=True); s.go(p, "/")
        p.evaluate("(() => { const d = document.querySelector('dialog[data-idle-warn]'); d.showModal(); })()")
        p.wait_for_timeout(300)
        s.box(p, "dialog[data-idle-warn]", "39-abmeldehinweis.jpg")
        p.evaluate("document.querySelector('dialog[data-idle-warn]').close()")

    def p40() -> None:
        p = s.page("lea", card=True); s.go(p, "/profil/sicherheit"); s.box(p, "#passkey", "40-passkey.jpg")

    def p41() -> None:
        p = s.page("ben", card=True); s.go(p, "/")
        p.evaluate("document.querySelector('[data-passkey-hint]').hidden = false")
        s.box(p, "[data-passkey-hint]", "41-passkey-hinweis.jpg", closest="[data-passkey-hint]")

    def p42() -> None:
        p = s.page("anna"); s.go(p, "/admin/einstellungen?bereich=wartung"); s.save(p, "42-wartung.jpg")

    def p43() -> None:
        p = s.page("anna")      # this one at 1.5× like the page around it; s.go(p, "/")
        s.box(p, "form[action$='/versionshinweis/aus']", "43-neue-version.jpg", closest=".notice, section")

    def p44() -> None:
        p = s.page("anna"); s.go(p, "/admin/verarbeitungsverzeichnis")
        p.evaluate("document.querySelector('[data-record-notes]').remove()")     # "opened without HTTPS": only here
        s.save(p, "44-verarbeitungsverzeichnis.jpg")

    return {k[1:]: v for k, v in locals().items() if k.startswith("p") and k[1:3].isdigit()}


BOOKS_ISBN = {b[0]: isbn13(n * 1111) for n, b in enumerate(BOOKS, 1)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("lang", choices=["de", "en"])
    ap.add_argument("only", nargs="*", help="file name prefixes, e.g. 08 19")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    out = args.out or (ROOT / "docs/manual/img" / ("" if args.lang == "de" else "en"))
    out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright
    _app, server, base = start(args.lang)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            s = Shooter(browser, base, args.lang, out)
            todo = shots(s)
            for key, fn in sorted(todo.items()):
                if args.only and not any(key.startswith(o[:2]) for o in args.only):
                    continue
                try:
                    fn()
                    print("ok  ", key, flush=True)
                except Exception as exc:  # noqa: BLE001 – report every picture, carry on with the others
                    print("FAIL", key, type(exc).__name__, str(exc).splitlines()[0][:160], flush=True)
            browser.close()
    finally:
        server.shutdown()
        shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    main()

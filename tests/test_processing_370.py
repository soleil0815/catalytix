"""3.7.0: record of processing activities (Art. 30 GDPR) under Settings → Privacy: the admin fills in controller,
data protection officer and operation; everything else follows the current settings and keeps the additions."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CATALYTIX_DATA_DIR", tempfile.mkdtemp(prefix="catalytix-test-"))

from test_app import BaseCase  # noqa: E402

from catalytix import backup, diagnostics, processing  # noqa: E402
from catalytix.models import DEFAULT_SETTINGS, db, get_setting, set_setting  # noqa: E402

URL = "/admin/verarbeitungsverzeichnis"
FULL = {"vvt_controller_name": "Ausbildungsinstitut Beispiel", "vvt_controller_address": "Musterweg 1\n12345 Musterstadt",
        "vvt_controller_email": "info@firma.local", "vvt_dpo_name": "Dana Schutz", "vvt_dpo_email": "dsb@firma.local",
        "vvt_operation": "own", "vvt_legal_basis": "contract"}


class ProcessingRecordTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.make_user("admin", "admin")
        self.make_user("bib", "librarian")
        self.login("admin")

    def put(self, **values):
        for k, v in values.items():
            set_setting(k, v)
        db.session.commit()

    def items(self, key):
        return " | ".join(next(s for s in processing.sections() if s.key == key).items)

    def page(self, url=URL, **kw):
        r = self.c.get(url, **kw)
        self.assertEqual(r.status_code, 200, url)
        return r.get_data(as_text=True)

    def test_only_admins(self):
        self.login("bib")
        for url in (URL, URL + "/druck"):
            self.assertEqual(self.c.get(url).status_code, 403)
        self.assertEqual(self.c.post(URL, data=FULL).status_code, 403)
        self.assertEqual(get_setting("vvt_controller_name"), "")

    def test_fields_match_the_settings(self):
        stored = {k for k in DEFAULT_SETTINGS if k.startswith("vvt_")}
        self.assertEqual(stored, set(processing.FIELDS) | {"vvt_updated"})
        page = self.page()
        for name in processing.FIELDS:
            self.assertIn(f'name="{name}"', page)

    def test_missing_entries_until_complete(self):
        self.assertEqual([n for n, _l in processing.missing()],
                         ["vvt_controller_name", "vvt_controller_address", "vvt_controller_email", "vvt_dpo_name",
                          "vvt_dpo_email", "vvt_operation"])
        page = self.page()
        for name, _label in processing.missing():
            self.assertIn(f'href="#f-{name}"', page)
            self.assertIn(f'id="f-{name}"', page)
        self.assertIn("Es fehlen noch 6 Pflichtangaben", self.page("/admin/einstellungen?bereich=datenschutz"))
        self.assertIn("Entwurf", self.page(URL + "/druck"))
        self.c.post(URL, data=FULL)
        self.assertEqual(processing.missing(), [])
        self.assertIn("Alle Pflichtangaben sind ausgefüllt", self.page("/admin/einstellungen?bereich=datenschutz"))
        printed = self.page(URL + "/druck")
        self.assertNotIn("Entwurf", printed)
        self.assertNotIn("fehlt noch", printed)
        for text in ("Ausbildungsinstitut Beispiel", "Musterweg 1\n12345 Musterstadt", "Dana Schutz", "Art. 6 Abs. 1 Buchst. b"):
            self.assertIn(text, printed)

    def test_no_officer_and_provider(self):
        self.put(vvt_dpo_none="1", vvt_operation="provider")
        names = [n for n, _l in processing.missing()]
        self.assertNotIn("vvt_dpo_name", names)
        self.assertIn("vvt_provider", names)
        self.assertIn("Auftragsverarbeitung", " ".join(processing.notes()))
        self.assertIn("Dienstleister", self.items("recipients"))
        self.put(vvt_dpa="yes")
        self.assertNotIn("Auftragsverarbeitung", " ".join(processing.notes()))
        self.assertIn("Kein Datenschutzbeauftragter bestellt", self.page(URL + "/druck"))

    def test_follows_the_settings_and_keeps_additions(self):
        self.c.post(URL, data={**FULL, "vvt_add_deletion": "Konten: sechs Monate nach Ausbildungsende"})
        self.assertIn("12 Monate nach der Rückgabe", self.page(URL + "/druck"))
        self.put(retention_months="3")
        printed = self.page(URL + "/druck")
        self.assertIn("3 Monate nach der Rückgabe", printed)
        self.assertNotIn("12 Monate", printed)
        self.assertIn("sechs Monate nach Ausbildungsende", printed)
        self.put(retention_months="0")
        self.assertIn("keine automatische Löschung", self.items("deletion"))
        self.assertNotIn("Automatische Löschung", self.items("measures"))
        self.assertIn("nie", " ".join(processing.notes()))

    def test_optional_functions_only_when_switched_on(self):
        everything = " ".join(i for s in processing.sections() for i in s.items)
        for word in ("Vormerkung verliehener", "Mailserver mail", "Google (", "Verzeichnisdienst", "Selbstregistrierung"):
            self.assertNotIn(word, everything)
        self.put(reservations_enabled="1", mail_enabled="1", smtp_host="mail.firma.local", reading_sample_google="1",
                 ldap_enabled="1", ldap_server="dc1.firma.local", ldap_bind_dn="CN=svc,DC=firma,DC=local",
                 registration_mode="approval", ldap_security="ldaps")
        everything = " ".join(i for s in processing.sections() for i in s.items)
        for word in ("Vormerkung verliehener", "Mailserver mail.firma.local", "Google (", "Verzeichnisdienst dc1.firma.local",
                     "Selbstregistrierung", "USA", "Alle Personen im Active Directory",
                     "Verschlüsselte Verbindung zum Active Directory", "Verschlüsselte Verbindung zum Mailserver"):
            self.assertIn(word, everything)

    def test_periods_come_from_the_code(self):
        self.assertIn(f"nach {diagnostics.LOG_KEEP_DAYS} Tagen", self.items("deletion"))
        self.put(backup_keep="7")
        with mock.patch.object(backup, "supported", return_value=True):
            self.assertIn("Die neuesten 7", self.items("deletion"))
            self.assertIn(f"höchstens {backup.UPDATE_MAX_DAYS} Tage", self.items("deletion"))
            self.put(backup_enabled="0")
            self.assertNotIn("Datensicherungen", self.items("deletion"))

    def test_https_only_when_used(self):
        self.assertNotIn("(HTTPS)", self.page(URL + "/druck"))
        self.assertIn("ohne HTTPS geöffnet", self.page())
        page = self.page(URL + "/druck", base_url="https://localhost")
        # the session of the test client belongs to http as well – the page is the record, not the sign-in
        self.assertIn("(HTTPS)", page)

    def test_two_factor_policy(self):
        self.put(mfa_policy="all")
        self.assertIn("Pflicht für alle", self.items("measures"))
        self.assertNotIn("gelockert", self.items("measures"))
        self.put(mfa_internal="skip")
        self.assertIn("gelockert", self.items("measures"))

    def test_input_is_cleaned_and_escaped(self):
        self.c.post(URL, data={**FULL, "vvt_controller_name": "  A\nB\x00 <script>x</script> ", "vvt_operation": "quatsch",
                               "vvt_legal_basis": "nix", "vvt_add_data": "x" * 9000, "library_name": "Fremd"})
        self.assertEqual(get_setting("vvt_controller_name"), "A B <script>x</script>")
        self.assertEqual(get_setting("vvt_operation"), "")
        self.assertEqual(get_setting("vvt_legal_basis"), "")
        self.assertEqual(len(get_setting("vvt_add_data")), processing.TEXT_MAX)
        self.assertNotEqual(get_setting("library_name"), "Fremd")
        for url in (URL, URL + "/druck"):
            self.assertNotIn("<script>x</script>", self.page(url))

    def test_date_changes_only_with_a_change(self):
        self.c.post(URL, data=FULL)
        self.put(vvt_updated="2026-01-02T03:04:05")
        self.c.post(URL, data=FULL)
        self.assertEqual(get_setting("vvt_updated"), "2026-01-02T03:04:05")
        self.c.post(URL, data={**FULL, "vvt_dept": "IT"})
        self.assertNotEqual(get_setting("vvt_updated"), "2026-01-02T03:04:05")

    def test_privacy_tab_does_not_touch_the_record(self):
        self.c.post(URL, data=FULL)
        self.c.post("/admin/einstellungen", data={"bereich": "datenschutz", "retention_months": "6"})
        self.assertEqual(get_setting("vvt_dpo_name"), "Dana Schutz")

    def test_diagnostic_package_never_contains_the_entries(self):
        self.c.post(URL, data={**FULL, "vvt_add_measures": "Tresorraum Quarkhausen"})
        r = self.c.post("/admin/diagnosepaket", data={"tage": "1", "ohne_tests": "1"})
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(r.data)) as z:
            text = "\n".join(z.read(n).decode("utf-8") for n in z.namelist())
        for word in ("Dana Schutz", "Ausbildungsinstitut Beispiel", "Musterweg", "Quarkhausen", "dsb@firma.local"):
            self.assertNotIn(word, text)

    def test_english(self):
        self.c.post("/sprache/en")
        from flask import g
        for url in (URL, URL + "/druck"):
            g.pop("_catalytix_locale", None)
            self.assertIn("Record of processing", self.page(url))


if __name__ == "__main__":
    unittest.main()

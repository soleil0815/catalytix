"""Record of processing activities (Verzeichnis von Verarbeitungstätigkeiten, Art. 30 GDPR) – since 3.7.0.

The admin fills in once what the program cannot know (controller, data protection officer, who runs the server,
legal basis). Everything else is derived from the current settings each time the record is shown, so it is right
again as soon as a setting changes. Every derived part has a field for additions, which is never touched.

Rule for the derived texts: only what the code really does – when storage, a period or an outgoing connection
changes elsewhere, change it here as well (tests/test_processing_370.py).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from flask import has_request_context, request

from .i18n import _, _n
from .models import DiagAlias, get_bool, get_int, get_setting, set_setting

TEXT_MAX = 2000
LINE_MAX = 200
CHOICES: dict[str, tuple[str, ...]] = {
    "vvt_dpo_none": ("0", "1"),
    "vvt_operation": ("", "own", "provider"),
    "vvt_dpa": ("", "yes", "no"),
    "vvt_legal_basis": ("", "contract", "public", "legitimate", "legal", "consent"),
}
LINES = ("vvt_controller_name", "vvt_controller_head", "vvt_controller_phone", "vvt_controller_email",
         "vvt_dpo_name", "vvt_dpo_phone", "vvt_dpo_email", "vvt_dept", "vvt_contact")
TEXTS = ("vvt_controller_address", "vvt_dpo_address", "vvt_provider", "vvt_legal_note", "vvt_add_purposes",
         "vvt_add_subjects", "vvt_add_data", "vvt_add_recipients", "vvt_add_transfer", "vvt_add_deletion",
         "vvt_add_measures")
FIELDS = LINES + TEXTS + tuple(CHOICES)


@dataclass(frozen=True)
class Section:
    """One derived part of the record: what the program states plus the admin's additions."""
    key: str
    title: str
    items: list[str]
    extra: str
    hint: str = ""

    @property
    def field(self) -> str:
        return f"vvt_add_{self.key}"


def clean(name: str, raw: str) -> str:
    """A form value as it is stored: choices only from the list, single lines without breaks, sizes limited."""
    raw = "".join(c for c in raw.replace("\r\n", "\n").replace("\r", "\n") if c == "\n" or c.isprintable())
    if name in CHOICES:
        return raw if raw in CHOICES[name] else CHOICES[name][0]
    if name in LINES:
        return " ".join(raw.split())[:LINE_MAX]
    return raw.strip()[:TEXT_MAX]


def save(form: Any) -> None:
    """Store the form (nothing is committed). The date shows when the entries were last changed."""
    changed = False
    for name in FIELDS:
        value = clean(name, form.get(name) or "")
        if value != get_setting(name):
            set_setting(name, value)
            changed = True
    if changed:
        set_setting("vvt_updated", datetime.now().isoformat(timespec="seconds"))


def updated() -> datetime | None:
    try:
        return datetime.fromisoformat(get_setting("vvt_updated"))
    except ValueError:
        return None


def started() -> bool:
    return bool(get_setting("vvt_updated"))


# ------------------------------------------------------------------ mandatory entries

def missing() -> list[tuple[str, str]]:
    """Mandatory entries that are still empty: (field, label)."""
    def empty(*names: str) -> bool:
        return not any(get_setting(n) for n in names)
    out = []
    if empty("vvt_controller_name"):
        out.append(("vvt_controller_name", _("Verantwortlicher: Einrichtung")))
    if empty("vvt_controller_address"):
        out.append(("vvt_controller_address", _("Verantwortlicher: Anschrift")))
    if empty("vvt_controller_phone", "vvt_controller_email"):
        out.append(("vvt_controller_email", _("Verantwortlicher: Telefon oder E-Mail")))
    if not get_bool("vvt_dpo_none"):
        if empty("vvt_dpo_name"):
            out.append(("vvt_dpo_name", _("Datenschutzbeauftragter: Name")))
        if empty("vvt_dpo_phone", "vvt_dpo_email", "vvt_dpo_address"):
            out.append(("vvt_dpo_email", _("Datenschutzbeauftragter: Kontakt")))
    operation = get_setting("vvt_operation")
    if not operation:
        out.append(("vvt_operation", _("Betrieb des Servers")))
    elif operation == "provider" and empty("vvt_provider"):
        out.append(("vvt_provider", _("Dienstleister: Name und Anschrift")))
    return out


def notes() -> list[str]:
    """Things the data protection officer will ask about (not mandatory entries of the record itself)."""
    out = []
    if not get_setting("vvt_legal_basis"):
        out.append(_("Die Rechtsgrundlage ist noch nicht ausgewählt."))
    if get_setting("vvt_operation") == "provider" and get_setting("vvt_dpa") != "yes":
        out.append(_("Für den Dienstleister ist kein Vertrag zur Auftragsverarbeitung (Art. 28 DSGVO) angegeben."))
    if get_int("retention_months", 12) <= 0:
        out.append(_("Die Aufbewahrung steht auf „nie“: Abgeschlossene Ausleihen werden nicht automatisch gelöscht."))
    if has_request_context() and not request.is_secure:
        out.append(_("Diese Seite ist ohne HTTPS geöffnet. Die verschlüsselte Übertragung steht deshalb nicht unter "
                     "den Schutzmaßnahmen – öffnen Sie die Seite dafür über die https-Adresse."))
    return out


# ------------------------------------------------------------------ choices as text

def legal_bases() -> dict[str, str]:
    return {
        "contract": _("Vertrag, z. B. Ausbildungs- oder Nutzungsvertrag (Art. 6 Abs. 1 Buchst. b DSGVO)"),
        "legal": _("rechtliche Verpflichtung (Art. 6 Abs. 1 Buchst. c DSGVO)"),
        "public": _("Aufgabe im öffentlichen Interesse, z. B. öffentliche Schule oder Hochschule "
                    "(Art. 6 Abs. 1 Buchst. e DSGVO)"),
        "legitimate": _("berechtigtes Interesse (Art. 6 Abs. 1 Buchst. f DSGVO)"),
        "consent": _("Einwilligung (Art. 6 Abs. 1 Buchst. a DSGVO)"),
    }


def operations() -> dict[str, str]:
    return {"own": _("eigener Server der Einrichtung"), "provider": _("Server bei einem Dienstleister")}


# ------------------------------------------------------------------ derived from the settings

def _ldap() -> bool:
    return get_bool("ldap_enabled")


def _directory_cache() -> bool:
    return _ldap() and get_bool("ldap_cache_enabled") and bool(get_setting("ldap_bind_dn").strip())


def _mail() -> bool:
    return get_bool("mail_enabled") and bool(get_setting("smtp_host"))


def _registration() -> bool:
    return get_setting("registration_mode") in ("approval", "open")


def _purposes() -> list[str]:
    out = [_("Verwaltung des Buchbestands und der Ausleihe (wer hat welches Buch bis wann)"),
           _("Anmeldung und Schutz vor unbefugtem Zugriff")]
    if get_bool("reservations_enabled"):
        out.append(_("Vormerkung verliehener Bücher"))
    if _mail():
        out.append(_("Benachrichtigungen per E-Mail, z. B. Erinnerungen und Mahnungen"))
    if _registration():
        out.append(_("Selbstregistrierung neuer Leser"))
    if _directory_cache():
        out.append(_("Schnelle Personensuche beim Verleihen (Zwischenspeicher aus dem Active Directory)"))
    return out


def _subjects() -> list[str]:
    out = [_("Leser der Bibliothek"), _("Personal der Bibliothek (Verwalter und Administratoren)")]
    if _directory_cache():
        out.append(_("Alle Personen im Active Directory, die die Bibliothek nutzen dürfen – auch ohne Ausleihe"))
    return out


def _data() -> list[str]:
    out = [_("Konto: Name, Benutzername, E-Mail-Adresse, Rolle, Gruppen, Sprache, letzte Anmeldung"),
           _("Ausleihen: Buch, Ausleih-, Fälligkeits- und Rückgabedatum, Verlängerungen, Notiz, bearbeitende Person")]
    if get_bool("reservations_enabled"):
        out.append(_("Vormerkungen: Buch, Zeitpunkt, Status"))
    out.append(_("Anmeldung: Passwort lokaler Konten nur als Hash; bei Zwei-Faktor-Anmeldung und Passkeys die "
                 "registrierten Schlüssel; angemeldete Sitzungen mit Zeitpunkt"))
    out.append(_("Fehlgeschlagene Anmeldungen: Benutzername, IP-Adresse, Zeitpunkt"))
    out.append(_("Technisches Protokoll: Benutzername, Ereignis, Zeitpunkt, gegebenenfalls IP-Adresse"))
    if _mail():
        out.append(_("E-Mail-Protokoll: Empfänger, Betreff, Zeitpunkt, Ergebnis des Versands"))
    if _ldap():
        out.append(_("Active Directory: Kennung und Pfad des Kontos im Verzeichnis"))
    if DiagAlias.query.count():
        out.append(_("Diagnosepaket: Zuordnung der Platzhalter zu echten Benutzernamen und Adressen (nur auf dem Server)"))
    out.append(_("Besondere Kategorien personenbezogener Daten (Art. 9 DSGVO) sind nicht vorgesehen."))
    return out


def _recipients() -> list[str]:
    out = [_("Personal der Bibliothek, soweit für die Aufgabe nötig (Rollen Verwalter und Administrator)")]
    if _ldap():
        out.append(_("Verzeichnisdienst {server}: Benutzername und Passwort zur Prüfung bei der Anmeldung",
                     server=get_setting("ldap_server") or "–"))
    if _mail():
        out.append(_("Mailserver {server}: E-Mail-Adresse und Inhalt der Benachrichtigungen",
                     server=get_setting("smtp_host")))
    if get_bool("reading_sample_google"):
        out.append(_("Google (Leseproben): IP-Adresse der Person – erst, wenn sie das Laden ausdrücklich bestätigt"))
    if get_setting("vvt_operation") == "provider":
        out.append(_("Dienstleister, der den Server betreibt (siehe oben)"))
    out.append(_("Abfragen nach Buchdaten (nur die ISBN) und nach neuen Programmversionen enthalten keine Angaben über "
                 "Personen."))
    return out


def _transfer() -> list[str]:
    if get_bool("reading_sample_google"):
        return [_("Leseproben von Google Books: Eine Verarbeitung in den USA ist möglich – erst nach Bestätigung durch "
                  "die Person.")]
    return [_("Das Programm selbst übermittelt keine Personendaten in Länder außerhalb der EU.")]


def _deletion() -> list[str]:
    from . import backup
    from .diagnostics import LOG_KEEP_DAYS
    months = max(0, get_int("retention_months", 12))
    out = []
    if months:
        out.append(_n("Abgeschlossene Ausleihen: {n} Monat nach der Rückgabe",
                      "Abgeschlossene Ausleihen: {n} Monate nach der Rückgabe", months))
        out.append(_n("E-Mail-Protokoll und erledigte Vormerkungen: nach {n} Monat; Einträge zu laufenden Ausleihen "
                      "bleiben bis zu deren Ende",
                      "E-Mail-Protokoll und erledigte Vormerkungen: nach {n} Monaten; Einträge zu laufenden Ausleihen "
                      "bleiben bis zu deren Ende", months))
    else:
        out.append(_("Abgeschlossene Ausleihen, erledigte Vormerkungen und E-Mail-Protokoll: keine automatische Löschung "
                     "eingestellt"))
    out.append(_("Konten: beim Löschen durch die Administration, samt Ausleihverlauf und E-Mail-Protokoll der Person"))
    if _registration():
        out.append(_("Unbestätigte Selbstregistrierungen: nach 7 Tagen"))
    if _directory_cache():
        out.append(_("Zwischenspeicher aus dem Active Directory: beim nächsten Abgleich, sobald die Person dort "
                     "deaktiviert, gelöscht oder nicht mehr berechtigt ist"))
    out.append(_("Fehlgeschlagene Anmeldungen: nach etwa einem Tag"))
    out.append(_("Angemeldete Sitzungen: beim Abmelden, sonst spätestens etwa eine Woche nach der letzten Nutzung"))
    out.append(_("Technisches Protokoll: nach {days} Tagen", days=LOG_KEEP_DAYS))
    if backup.supported() and get_bool("backup_enabled"):
        out.append(_n("Datensicherungen: Die neueste wird aufbewahrt; Sicherungen vor einem Update zusätzlich höchstens "
                      "{days} Tage. Gelöschte Daten sind so lange noch in den Sicherungen enthalten.",
                      "Datensicherungen: Die neuesten {n} (täglich eine) werden aufbewahrt; Sicherungen vor einem Update "
                      "zusätzlich höchstens {days} Tage. Gelöschte Daten sind so lange noch in den Sicherungen enthalten.",
                      backup.keep_count(), days=backup.UPDATE_MAX_DAYS))
    return out


def _measures() -> list[str]:
    from . import autologout, backup, twofa
    from .models import MIN_PASSWORD_LENGTH
    out = [_("Zugriff nach Rollen: Leser sehen nur ihre eigenen Ausleihen"),
           _("Passwörter lokaler Konten: mindestens {n} Zeichen, nur als Hash gespeichert", n=MIN_PASSWORD_LENGTH),
           _("Vorübergehende Sperre nach mehreren fehlgeschlagenen Anmeldungen")]
    out.append({
        "all": _("Zwei-Faktor-Anmeldung: Pflicht für alle"),
        "librarians": _("Zwei-Faktor-Anmeldung: Pflicht für Verwalter und Administratoren, für Leser freiwillig"),
        "admins": _("Zwei-Faktor-Anmeldung: Pflicht für Administratoren, sonst freiwillig"),
    }.get(get_setting("mfa_policy"), _("Zwei-Faktor-Anmeldung: für alle möglich, freiwillig")))
    if get_setting("mfa_policy") in ("all", "librarians", "admins") and twofa.internal_mode() != "same":
        out[-1] += " " + _("(im internen Netz gelockert)")
    hours = autologout.general_hours()
    out.append(_n("Automatische Abmeldung nach {n} Stunde ohne Aktivität",
                  "Automatische Abmeldung nach {n} Stunden ohne Aktivität", hours))
    admin = autologout.admin_minutes()
    if admin is not None and admin < hours * 60:
        out[-1] += _(", für Administratoren nach {n} Minuten", n=admin)
    if has_request_context() and request.is_secure:
        out.append(_("Verschlüsselte Übertragung im Browser (HTTPS)"))
    if _mail() and get_setting("smtp_security") in ("starttls", "ssl"):
        out.append(_("Verschlüsselte Verbindung zum Mailserver"))
    if _ldap() and get_setting("ldap_security") in ("starttls", "ldaps"):
        out.append(_("Verschlüsselte Verbindung zum Active Directory"))
    out.append(_("Zugangsdaten für Mailserver und Active Directory sowie die Schlüssel der Authenticator-Apps sind in der "
                 "Datenbank verschlüsselt"))
    if backup.supported() and get_bool("backup_enabled"):
        out.append(_("Tägliche Datensicherung mit Prüfung"))
    out.append(_("Nur technisch notwendige Cookies, keine Auswertung des Nutzungsverhaltens"))
    if get_int("retention_months", 12) > 0:
        out.append(_("Automatische Löschung nach Ablauf der Fristen"))
    return out


def sections() -> list[Section]:
    """The derived parts in the order of Art. 30(1) GDPR."""
    def add(key: str) -> str:
        return get_setting(f"vvt_add_{key}")
    return [
        Section("purposes", _("Zwecke der Verarbeitung"), _purposes(), add("purposes")),
        Section("subjects", _("Betroffene Personen"), _subjects(), add("subjects"),
                _("z. B. Auszubildende, Beschäftigte, Gäste")),
        Section("data", _("Daten"), _data(), add("data")),
        Section("recipients", _("Empfänger"), _recipients(), add("recipients"),
                _("z. B. Betreiber des Mailservers, IT-Dienstleister mit Fernzugriff")),
        Section("transfer", _("Übermittlung in Drittländer"), _transfer(), add("transfer"),
                _("z. B. wenn der Mailserver oder der Server außerhalb der EU steht")),
        Section("deletion", _("Löschfristen"), _deletion(), add("deletion"),
                _("z. B. wann Konten ausgeschiedener Personen gelöscht werden")),
        Section("measures", _("Technische und organisatorische Maßnahmen"), _measures(), add("measures"),
                _("z. B. abgeschlossener Serverraum, Zugriff auf die Datensicherungen, Schulung des Personals")),
    ]

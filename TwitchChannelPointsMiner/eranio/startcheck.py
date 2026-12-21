"""Startprüfungen (3.2.2): Pflicht-Passwort und Auflösung des Twitch-Kontonamens.

Die Prüfungen laufen im Python-Startpfad (``launcher.run`` und ``compat``), damit
auch Installationen mit alter run.py nicht an der neuen Startdatei hängen.
"""

import os
import re
from pathlib import Path

MIN_PASSWORD_LENGTH = 8
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{1,25}")
PLACEHOLDER_USERNAME = "__USERNAME__"
PANEL_MARKER = "P_SERVER_UUID"

PASSWORD_MESSAGE = (
    "FEHLER: Das Passwort für das Dashboard (Variable CONFIG_PASSWORD) fehlt oder ist "
    "zu kurz (mindestens {minimum} Zeichen). Der Miner startet nicht. "
    "So geht es: Im Panel unter Startup die Variable 'Passwort für die "
    "Einstellungsseite' (CONFIG_PASSWORD) mit mindestens {minimum} Zeichen setzen, "
    "speichern und den Server neu starten."
)

NO_ACCOUNT_MESSAGE = (
    "FEHLER: Es ist kein Twitch-Konto bekannt. Es gibt weder den Twitch-Benutzernamen "
    "(Variable TWITCH_USER) noch eine gespeicherte Anmeldung (Ordner cookies). "
    "So geht es: Im Panel unter Startup den Twitch-Benutzernamen eintragen, "
    "den Server neu starten und die Anmeldung mit dem Aktivierungscode abschließen. "
    "Danach darf die Variable wieder geleert werden."
)

SEVERAL_ACCOUNTS_MESSAGE = (
    "FEHLER: Im Ordner cookies liegen Anmeldungen für mehrere Konten ({names}) und der "
    "Twitch-Benutzername (Variable TWITCH_USER) ist leer. "
    "So geht es: Im Panel unter Startup den gewünschten Benutzernamen eintragen."
)


def password_problem(password):
    """Deutsche Meldung, wenn das Passwort fehlt oder zu kurz ist, sonst None."""
    if isinstance(password, str) and len(password.strip()) >= MIN_PASSWORD_LENGTH:
        return None
    return PASSWORD_MESSAGE.format(minimum=MIN_PASSWORD_LENGTH)


def effective_password(password=None):
    return password or os.environ.get("CONFIG_PASSWORD") or None


def stored_accounts(base=None):
    """Kontonamen, für die unter ``cookies`` eine Anmeldung gespeichert ist."""
    folder = Path(base) if base else Path().absolute()
    folder = folder / "cookies"
    names = set()
    try:
        files = list(folder.glob("*.pkl"))
    except OSError:
        return []
    for file in files:
        name = file.stem
        if name.endswith("-android"):
            name = name[: -len("-android")]
        if USERNAME_PATTERN.fullmatch(name):
            names.add(name)
    return sorted(names, key=str.lower)


def usable_username(value):
    return (
        isinstance(value, str)
        and value.strip() != PLACEHOLDER_USERNAME
        and USERNAME_PATTERN.fullmatch(value.strip()) is not None
    )


def resolve_username(configured, base=None):
    """(Name, Meldung): der Name aus der Einstellung, sonst aus der gespeicherten Anmeldung."""
    if usable_username(configured):
        return configured.strip(), None
    accounts = stored_accounts(base)
    if len(accounts) == 1:
        return accounts[0], None
    if accounts:
        return None, SEVERAL_ACCOUNTS_MESSAGE.format(names=", ".join(accounts))
    return None, NO_ACCOUNT_MESSAGE


def running_in_panel():
    return bool(os.environ.get(PANEL_MARKER))

# Twitch Channel Miner Next Gen

Version 3.3.21

Ein Skript, das Streams für dich "ansieht" und dabei Kanalpunkte sammelt. Es wartet, bis ein Streamer live geht, holt den Bonus-Kasten ab, nimmt Raids mit, hält Watch-Streaks, sammelt Drops und kann auf Vorhersagen wetten. Alles lässt sich in einem Dashboard im Browser verfolgen und einstellen.

Mehr zu Kanalpunkten: https://help.twitch.tv/s/article/channel-points-guide

## Neu in 3.3

- Einstellungsseite im Browser: Streamer, Kategorien, Wetten, Logs, Gastansicht und weitere Optionen werden dort geändert, die Konfigurationsdatei muss nicht mehr von Hand bearbeitet werden.
- Passwortschutz mit `CONFIG_PASSWORD`. Wer das Passwort eingibt, bekommt ein signiertes Anmelde-Cookie (30 Tage). Wird das Passwort geändert, enden alle Sitzungen. Nach 5 falschen Versuchen wird die Adresse 15 Minuten gesperrt.
- Gästeansicht: Der Besitzer legt fest, was Besucher ohne Anmeldung sehen (Drops ausblenden, Kanalliste aus, Auswahl oder voll, Zeitraum, Punkte und Streaks anzeigen oder nicht).
- Überarbeitetes Design, wahlweise hell oder dunkel.
- Dashboard und Einstellungsseite lassen sich auf Handy und Tablet bedienen.
- Die Statistik liegt in einer SQLite-Datenbank (`analytics.sqlite3`) statt in vielen einzelnen JSON-Dateien. Vorhandene alte Dateien werden beim Start automatisch übernommen.
- Tagesberichte stehen ebenfalls in der Datenbank. Alte `report_*.xlsx` werden importiert und archiviert, eine Excel-Datei gibt es auf Wunsch als Download.
- Automatisches Aufräumen beim Start: Reste alter Programmdateien und alte Sicherungsdateien werden entfernt bzw. in ein geprüftes Archiv unter `config/_archiv` gepackt. Mit `ERANIO_CLEANUP=0` lässt es sich abschalten.
- Update-Prüfung beim Start (siehe unten).
- Raids aller gefolgten Kanäle werden wieder mitgenommen, nicht nur die der gerade angesehenen.
- Die Zuschauzeit kann über GQL gemeldet werden (Option `watch_event_transport`, Standard ist `spade`).
- Standard-Versandweg wieder Spade.
- Freie Plätze werden jetzt immer mit passenden Kanälen aufgefüllt.

## Installation über das Pelican-Egg

Die Egg-Datei liegt im Repository unter
`egg-twitch-channel-points-miner/egg-twitch-channel-points-miner-python-auto--install.yaml`.

1. Im Pelican-Panel unter Admin, Eggs, Import die Datei hochladen (oder die Raw-Adresse der Datei auf GitHub angeben).
2. Einen Server mit dem Egg anlegen. Die Egg-Variablen werden im Panel unter Startup gesetzt.
3. Server starten.

Das Egg nutzt das Docker-Image `ghcr.io/pterodactyl/yolks:python_3.11` und den Startbefehl `python -u /home/container/run.py --port {{SERVER_PORT}}`. Das Dashboard ist also über die Hauptzuweisung (Port) des Servers erreichbar.

### Variablen

| Variable | Bedeutung |
|---|---|
| `CONFIG_PASSWORD` | Pflicht, mindestens 8 Zeichen. Schützt Einstellungsseite und Dashboard. |
| `TWITCH_USER` | Dein Twitch-Name. Wird nur für die erste Anmeldung gebraucht, danach darf das Feld leer bleiben. |
| `SERVER_NAME` | Titel, der im Dashboard angezeigt wird (Standard: Twitch Miner). |
| `TWITCH_ANDROID_LOGIN` | Optional. Rückgabe-Adresse der Android-Anmeldung, falls sie nicht in der Konsole eingegeben wird. |
| `TWITCH_PASS` | Wird nicht mehr benötigt, kann leer bleiben. |

### Hinweise

- Ohne `CONFIG_PASSWORD` (oder mit weniger als 8 Zeichen) bricht die Installation ab. Im Panel das Passwort setzen und neu installieren.
- Beim ersten Start zeigt die Konsole einen Aktivierungscode und eine Adresse. Den Code auf der Twitch-Seite eingeben und bestätigen. Die Anmeldung wird in `cookies` gespeichert, danach läuft der Miner ohne weitere Eingabe.
- Bei jedem Start holt `run.py` den aktuellen Stand des Branches `master` von GitHub und setzt den Programmcode darauf. Eigene Daten bleiben erhalten: `config`, `analytics`, `logs` und `cookies` werden von Updates und vom Aufräumen nicht angefasst.
- Eine vorhandene alte `run.py` wird als `run.py.v2-sicherung` gesichert, ihre Einstellungen werden beim Start in die neue Konfiguration übernommen.
- Das Dashboard nur hinter HTTPS (zum Beispiel über einen Reverse Proxy) öffentlich machen, sonst gehen Passwort und Cookie unverschlüsselt über die Leitung. Ein Proxy kann unter `trusted_proxies` eingetragen werden.

## Manuelle Installation

1. Repository klonen: `git clone https://github.com/Erani0/Twitch-Channel-Miner-Next-Gen.git`
2. Abhängigkeiten installieren: `pip install -r requirements.txt`
3. `run.py` anlegen, am einfachsten aus `TwitchChannelPointsMiner/eranio/templates/run.py` kopieren. Die Konfiguration entsteht in `config` und wird im Browser bearbeitet. Eine Beispielkonfiguration mit allen Optionen liegt in `config.example.py`.
4. Starten: `CONFIG_PASSWORD=meinpasswort python run.py --port 5000`

## Wettstrategien

- **MOST_VOTED**: wählt die Option mit den meisten Stimmen
- **HIGH_ODDS**: wählt die Option mit der höchsten Quote
- **PERCENTAGE**: wählt die Option mit dem höchsten Quotenanteil
- **SMART_MONEY**: wählt die Option, auf die einzelne Nutzer am meisten gesetzt haben
- **SMART**: folgt der Mehrheit, wenn der Abstand zwischen den beiden meistgewählten Optionen groß genug ist (`percentage_gap`), sonst gilt die höchste Quote
- **NUMBER_1 bis NUMBER_8**: wählt immer die Option mit dieser Nummer

Prozentsatz, Höchsteinsatz, Verzögerung und weitere Werte werden auf der Einstellungsseite gesetzt.

## Lizenz

GPL-3.0, siehe `LICENSE`.

Dieses Projekt basiert auf dem Twitch Channel Points Miner von Tkd-Alex, rdavydov und zarmstrong (GPL-3.0). Die Lizenz bleibt GPL-3.0, siehe `LICENSE`.

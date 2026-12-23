# CheckMySpeed

Fortlaufende Messung der Internetverbindung (Ping, Jitter, Paketverlust, Download/Upload) mit Protokoll und CSV-Export. Als Web-App (PWA) installierbar.

**App:** https://josontag-git.github.io/netz-monitor/

## Aufs iPhone
Adresse in **Safari** öffnen → **Teilen** → **Zum Home-Bildschirm** → Hinzufügen.

## Funktionen
- **Messen:** Standort auswählen (anlegen über „+ Neuer Standort …“), das Gerät wird an der Browserkennung erkannt.
- **Reporting:** Filter nach Zeitraum, Standort, Gerät und Uhrzeit, Vergleich, Verlauf und Liste auffälliger Messungen.
- **Einstellungen:** Soll-Download und Soll-Upload, Standorte, Gerätename, Messintervall und Testgrößen.
- **Anmeldung:** Die Web-App zeigt ohne Google-Anmeldung und Bestätigung durch den Admin nur die Anmeldeseite. Danach misst sie auch ohne Internet weiter. Kopien (Datei, Fritzbox-Programm) bleiben ohne Anmeldung nutzbar und kennen nur ihre eigenen Daten.
- **Geräte abgleichen:** Messungen, Standorte, Soll-Werte und Gerätenamen laufen in Echtzeit über die fest hinterlegte Firebase Realtime Database zusammen (`FIREBASE` in `netz-monitor.html`). Anmeldung mit Google; weitere Benutzer bestätigt der Admin in der App unter Einstellungen → „Benutzer“. Wer Admin ist, steht nur in den Regeln in Firebase (`database.rules.json`, Platzhalter `ADMIN_EMAIL` dort ersetzen). API-Schlüssel und Client-ID sind keine Geheimnisse, der Schutz liegt in den Regeln.
- **Fritzbox:** Zwei Wege, wählbar unter Einstellungen → „Fritzbox“. Entweder fragt die Cloud-Funktion in `functions/` die Fritzbox über ihre Internetadresse ab (nächster Punkt), oder das Programm `fritz_monitor.py` (eigenes Paket) läuft auf einem Rechner zu Hause, liest die Fritzbox aus und legt einen Auszug ohne Kennwort, IP- und MAC-Adressen unter `app/d/fritz-box` in der Datenbank ab. Die App zeigt ihn überall und nennt bei „Messen“ den Repeater, über den das Gerät verbunden ist; jede Messung speichert das mit. Der Admin trägt die Zugangsdaten unter Einstellungen → „Fritzbox“ am Rechner mit dem Programm ein. Die Datenbank-Regeln bleiben unverändert.
- **Fritzbox-Abruf in Firebase:** `functions/main.py` läuft im Firebase-Projekt (Blaze-Tarif) und wird von der App aufgerufen, wenn ein frischer Stand gebraucht wird, höchstens etwa alle 25 Sekunden. Einen Zeitplan gibt es nicht. Einrichten und Aktualisieren in der [Cloud Shell](https://shell.cloud.google.com/?project=check-my-speed): `rm -rf ~/netz-monitor && git clone https://github.com/josontag-git/netz-monitor.git ~/netz-monitor && bash ~/netz-monitor/functions/einrichten.sh`. Die Zugangsdaten liegen in der Datenbank unter `fritzcfg`; dafür gibt es bewusst keine Regel, also kann sie kein Benutzer lesen. `functions/fritz_monitor.py` ist dieselbe Datei wie im Paket.
- **Version:** steht im Footer; „Neue Version laden“ in den Einstellungen holt ein Update sofort.

## Aufbau
- `netz-monitor.html`: Quelle der App.
- `node build.mjs`: baut daraus `docs/` (GitHub Pages) mit Manifest-Tags, Service Worker (`sw-vorlage.js`) und neuer Versionsnummer in `docs/version.json`.
- Update: neue `netz-monitor.html` einchecken, `node build.mjs`, committen, pushen. Die installierte App zeigt dann „Neue Version verfügbar – tippen zum Laden“.

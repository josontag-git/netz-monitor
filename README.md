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
- **Fritzbox:** Das Programm `fritz_monitor.py` (eigenes Paket) läuft auf einem Rechner zu Hause, liest die Fritzbox aus und legt einen Auszug ohne Kennwort, IP- und MAC-Adressen unter `app/d/fritz-box` in der Datenbank ab. Die App zeigt ihn überall und nennt bei „Messen“ den Repeater, über den das Gerät verbunden ist; jede Messung speichert das mit. Der Admin trägt die Zugangsdaten unter Einstellungen → „Fritzbox“ am Rechner mit dem Programm ein. Die Datenbank-Regeln bleiben unverändert.
- **Version:** steht im Footer; „Neue Version laden“ in den Einstellungen holt ein Update sofort.

## Aufbau
- `netz-monitor.html`: Quelle der App.
- `node build.mjs`: baut daraus `docs/` (GitHub Pages) mit Manifest-Tags, Service Worker (`sw-vorlage.js`) und neuer Versionsnummer in `docs/version.json`.
- Update: neue `netz-monitor.html` einchecken, `node build.mjs`, committen, pushen. Die installierte App zeigt dann „Neue Version verfügbar – tippen zum Laden“.

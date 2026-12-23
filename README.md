# CheckMySpeed

Fortlaufende Messung der Internetverbindung (Ping, Jitter, Paketverlust, Download/Upload) mit Protokoll und CSV-Export. Als Web-App (PWA) installierbar.

**App:** https://josontag-git.github.io/netz-monitor/

## Aufs iPhone
Adresse in **Safari** öffnen → **Teilen** → **Zum Home-Bildschirm** → Hinzufügen.

## Funktionen
- **Messen:** Standort auswählen (anlegen über „+ Neuer Standort …“), das Gerät wird an der Browserkennung erkannt.
- **Reporting:** Filter nach Zeitraum, Standort, Gerät und Uhrzeit, Vergleich, Verlauf und Liste auffälliger Messungen.
- **Einstellungen:** Soll-Download und Soll-Upload, Standorte, Gerätename, Messintervall und Testgrößen.
- **Geräte abgleichen:** Messungen, Standorte, Soll-Werte und Gerätenamen laufen in Echtzeit über eine eigene Firebase Realtime Database zusammen (Server-Sent Events, ersatzweise Abfrage jede Minute). Einrichtung samt Regeln steht in der App unter Einstellungen. Adresse und Code liegen nur auf den Geräten, nie in diesem Repository. Ohne Abgleich geht es per CSV.
- **Version:** steht im Footer; „Neue Version laden“ in den Einstellungen holt ein Update sofort.

## Aufbau
- `netz-monitor.html`: Quelle der App.
- `node build.mjs`: baut daraus `docs/` (GitHub Pages) mit Manifest-Tags, Service Worker (`sw-vorlage.js`) und neuer Versionsnummer in `docs/version.json`.
- Update: neue `netz-monitor.html` einchecken, `node build.mjs`, committen, pushen. Die installierte App zeigt dann „Neue Version verfügbar – tippen zum Laden“.

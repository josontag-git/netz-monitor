# CheckMySpeed

Fortlaufende Messung der Internetverbindung (Ping, Jitter, Paketverlust, Download/Upload) mit Protokoll und CSV-Export. Als Web-App (PWA) installierbar.

**App:** https://josontag-git.github.io/netz-monitor/

## Aufs iPhone
Adresse in **Safari** öffnen → **Teilen** → **Zum Home-Bildschirm** → Hinzufügen.

## Funktionen
- **Messen:** Standort auswählen (anlegen über „+ Neuer Standort …“), das Gerät wird an der Browserkennung erkannt.
- **Reporting:** Filter nach Zeitraum, Standort, Gerät und Uhrzeit, Vergleich, Verlauf und Liste auffälliger Messungen.
- **Einstellungen:** Soll-Download und Soll-Upload, Standorte, Gerätename, Messintervall und Testgrößen.
- **Mehrere Geräte:** Jedes Gerät speichert nur lokal. CSV unter „Protokoll“ herunterladen und im Reporting eines anderen Geräts einlesen.

## Aufbau
- `netz-monitor.html`: Quelle der App.
- `node build.mjs`: baut daraus `docs/` (GitHub Pages) mit Manifest-Tags, Service Worker (`sw-vorlage.js`) und neuer Versionsnummer in `docs/version.json`.
- Update: neue `netz-monitor.html` einchecken, `node build.mjs`, committen, pushen. Die installierte App zeigt dann „Neue Version verfügbar – tippen zum Laden“.

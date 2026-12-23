#!/bin/bash
# Richtet den Fritzbox-Abruf im Firebase-Projekt ein. Gedacht für die Google Cloud Shell (Browser).
# Kann beliebig oft laufen, auch zum Aktualisieren.
set -euo pipefail
P=check-my-speed
R=europe-west1
SA=fritz-abruf@$P.iam.gserviceaccount.com
cd "$(dirname "$0")"
g() { gcloud --project "$P" --quiet "$@"; }

[ "$(gcloud billing projects describe "$P" --format='value(billingEnabled)')" = "True" ] || {
  echo "Das Projekt ist noch nicht im Blaze-Tarif. Bitte zuerst umstellen:"
  echo "https://console.firebase.google.com/project/$P/usage/details"; exit 1; }

echo "1/4 Dienste einschalten …"
g services enable cloudfunctions.googleapis.com run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com iam.googleapis.com

echo "2/4 Zugang der Funktion zur Datenbank …"
g iam service-accounts describe "$SA" >/dev/null 2>&1 || { g iam service-accounts create fritz-abruf --display-name "Fritzbox-Abruf"; sleep 10; }
g projects add-iam-policy-binding "$P" --member "serviceAccount:$SA" --role roles/firebasedatabase.admin --condition None >/dev/null
NR=$(gcloud projects describe "$P" --format='value(projectNumber)')
# Neue Projekte dürfen sonst nicht bauen
g projects add-iam-policy-binding "$P" --member "serviceAccount:$NR-compute@developer.gserviceaccount.com" --role roles/cloudbuild.builds.builder --condition None >/dev/null

echo "3/4 Funktion hochladen (dauert ein paar Minuten) …"
# Öffentlich aufrufbar, weil der Browser sie aufruft. Wer etwas darf, prüft die Funktion über die Datenbank-Regeln.
g functions deploy fritz --gen2 --region "$R" --runtime python313 --source . --entry-point fritz --trigger-http --allow-unauthenticated \
  --service-account "$SA" --memory 256Mi --concurrency 1 --max-instances 1 --timeout 60s >/dev/null

echo "4/4 Prüfen …"
C=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "https://$R-$P.cloudfunctions.net/fritz")
if [ "$C" = 401 ]; then echo; echo "Fertig. Jetzt in der App unter Einstellungen → „Fritzbox“ die Zugangsdaten eintragen."
else echo "Die Funktion antwortet unerwartet (HTTP $C). Bitte diese Meldung weitergeben."; exit 1; fi

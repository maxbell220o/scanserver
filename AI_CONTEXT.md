# Informationen für KI-Assistenten

## Projektzweck

Home-Assistant-App (Supervisor Ingress) zum Erkennen und Bedienen von
Mopria/eSCL-Netzwerkscannern. Der Funktionsumfang orientiert sich bei
Stapelverarbeitung an der Windows-Anwendung StapelScan. Ein MCP-Server ist
ausdrücklich nicht Teil der aktuellen Aufgabe.

## Hauptabläufe

- UI-Seiten: `/` (Scanner und Scannen), `/directories`, `/routes` (QR-Format),
  `/icloud`.
- `POST /api/scanners/discover` sucht per mDNS; manuelle Verbindung prüft
  Scanner-IP, Port und eSCL-Fähigkeiten.
- `POST /api/scan` scannt manuell oder sucht bei automatischer Ablage einen
  QR-Code. Im manuellen Modus werden Scan-IDs und Seitenvorschauen geliefert.
- `GET /api/scans` listet persistierte Stapel; `DELETE /api/scans/<id>` leert
  einen Stapel. Seiten können gedreht, gelöscht, sortiert und zugeschnitten
  werden. Noch offene Seiten und der manuelle Duplexzustand werden unter
  `/data/pending_scans` persistiert.
- `/api/scans/<id>/save` exportiert und lädt den Scan nach iCloud Drive. Ein
  iCloud-Upload ist Pflicht; bei Fehlern bleibt der Stapel zum erneuten Versuch
  erhalten. Exportdateien existieren nur temporär während des Uploads.
- `/api/directories` liest und erstellt Verzeichnisse in iCloud Drive unter
  `Scan Server`; es gibt keine lokale Ablage fertiger Scans.
- QR-Inhalt ist selbstbeschreibendes JSON, z. B.
  `{"app":"scanserver","version":1,"folder":"Rechnungen/2026","filename":"Rechnung","format":"pdf"}`.
  Der Server dekodiert und validiert es, erstellt aber keine QR-Grafiken.
  `pdf`, `pdf-single`, `jpg` und `png` sind unterstützte Formate. Vorhandene
  einfache QR-Regeln sind nur als Legacy-Fallback erhalten.
- iCloud wird über `/api/icloud/*` mit Rclone konfiguriert; Apple-2FA ist
  möglich.

## Daten und Sicherheit

- `DATA_DIR` (Home Assistant: `/data`) enthält Einstellungen, Rclone-Konfig
  und persistierte, noch nicht gespeicherte Scan-Entwürfe. Diese Entwürfe
  werden nach erfolgreichem Upload oder explizitem Leeren gelöscht.
- API-Anfragen akzeptiert die App nur vom Supervisor-Ingress (`172.30.32.2`;
  über `SUPERVISOR_IP` überschreibbar).
- Ordnerpfade müssen relativ bleiben; Pfadsegmente `..` sind ungültig.
- iCloud-Zugangsdaten weder protokollieren noch in Repository-Dateien ablegen.
- Keine beliebigen Netzwerk-URLs aus API-Eingaben abrufen. Scanner-Endpunkte
  kommen aus mDNS-Ergebnissen oder privaten LAN-Adressen.

## Entwicklung

Tests: `python -m unittest discover -s tests -v`. Netzwerk, mDNS, Rclone und
Apple-Login in Tests mocken. Lokale API-Tests benötigen
`SUPERVISOR_IP=127.0.0.1`.
